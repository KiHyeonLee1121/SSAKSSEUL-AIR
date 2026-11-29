"""Loopback dashboard for GPU perception and an isolated mission simulation."""
import argparse
import json
import logging
import signal
from collections import OrderedDict
from dataclasses import asdict, replace
from hashlib import sha256
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Lock, Thread
from time import gmtime, monotonic
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

from mission import OBSERVATION_MAX_AGE, Alignment, Mission, Sample, compare, fixture
from payload import CENTER, PROFILES, QUAD, Calibration, DetectionTrack, PayloadSettings
from replay import compare_recording, open_recorder
from runtime import Runtime
from telemetry import mavlink_receiver, tfluna_receiver

HERE = Path(__file__).resolve().parent
CHECKPOINT = HERE.parent / "we-meet cv모델 최종.pt"
PREVIEWS = {"rgb", "overlay", "left", "right", "depth"}
OPERATING_MODES = {"DETECTION", "DRY_RUN", "VIDEO_CAPTURE"}
FAULTS = {"MODE_REJECTED", "MODE_TIMEOUT", "PILOT_OVERRIDE", "TARGET_STALE",
          "RANGE_INVALID", "VIO_NOT_READY", "FC_LINK_LOST"}


class Controller:
    def __init__(self, runtime, profile_store=None, recorder=None):
        self.runtime = runtime
        self.lock = Lock()
        self.payload = PayloadSettings(profile_store, runtime.log)
        self.aim = self.payload.snapshot()["aim"]
        self.mode = "DETECTION"
        self.input_kind = "SYNTHETIC"
        self.track = DetectionTrack()
        self.capture_floor = 0.0
        self.mission = Mission(self.payload.active[self.payload.selected].alignment, observer=self.observe)
        self.session_id = str(uuid4())
        self.operations = OrderedDict()
        self.recorder = recorder

    def save_profile(self, profile, *, persist=True):
        # Preserve the legacy endpoint; current clients save an applied version explicitly.
        selected = self.payload.selected
        profiles = {**self.payload.active, selected: replace(self.payload.active[selected], alignment=profile)}
        version = self.payload.version + 1
        if persist and self.payload.path is not None:
            self.payload.save(profiles=profiles, version=version)
        self.payload.active, self.payload.version = profiles, version
        self.update_aim()

    def update_aim(self):
        self.aim = self.payload.snapshot()["aim"]
        self.track.reset()
        self.capture_floor = monotonic()

    def observe(self, index, now):
        if self.mode != "DRY_RUN":
            return None
        if self.input_kind == "SYNTHETIC":
            original = fixture(index, now)
            sample = replace(original, x=original.x + CENTER[0], y=original.y + CENTER[1])
        else:
            target = self.track.current
            if target is None or target["captured"] < self.capture_floor:
                return None
            sample = Sample(target["frame_id"], target["captured"], target["target_id"], *target["center"], None)
        x, y = self.aim["active_reference"]
        return replace(sample, x=sample.x - x, y=sample.y - y)

    def advance(self, now):
        frame = self.runtime.preview_for("overlay", now)
        self.track.observe(frame.metadata if frame else None, now)
        if self.mode != "DRY_RUN":
            return
        if self.input_kind == "RGB" and self.track.current is None:
            alignment = self.mission.alignment
            if alignment.sample is not None:
                alignment.reset()
                fresh = frame is not None and 0 <= now - frame.metadata["received"] <= OBSERVATION_MAX_AGE
                alignment.reason = "NO_OBSERVATION" if fresh else "TARGET_STALE"
        self.mission.tick(now)

    def tick(self):
        previous = last_recorded = None
        while not self.runtime.stop_event.wait(0.05):
            record = None
            with self.lock:
                now = monotonic()
                self.advance(now)
                state = (self.mission.state, self.mission.reason)
                sample = self.mission.alignment.sample
                if self.recorder and sample is not None and self.mission.operation is not None:
                    mission_id = self.mission.operation["id"]
                    key = (mission_id, sample.frame_id)
                    if key != last_recorded:
                        x, y = self.aim["active_reference"]
                        target = self.track.current if self.input_kind == "RGB" else None
                        record = {
                            "session_id": self.session_id, "mission_id": mission_id,
                            "config_version": self.payload.version, "profile_id": self.payload.selected,
                            "input": self.input_kind, "output": "SIMULATED",
                            "frame_id": sample.frame_id, "target_id": sample.target_id,
                            "captured": sample.captured, "evaluated": self.mission.alignment.decided,
                            "target_center": [x + sample.x, y + sample.y],
                            "active_reference": [x, y], "distance_error": sample.distance_error,
                            "bbox": target["bbox"] if target else None, "shape": target["shape"] if target else None,
                            "calibration_id": target["calibration_id"] if target else None,
                            "ready": self.mission.alignment.aligned, "reason": self.mission.alignment.reason,
                        }
                        last_recorded = key
                if state != previous:
                    detail = self.mission.alignment.snapshot()
                    profile_id, version = self.payload.selected, self.payload.version
                    reference = self.aim["active_reference"]
            if state != previous:
                self.runtime.log("SIMULATION_STATE", state=state[0], reason=state[1],
                                 session_id=self.session_id, profile_id=profile_id, config_version=version,
                                 active_reference=reference, alignment=detail, output="SIMULATED")
                previous = state
            if record:
                self.recorder.info(json.dumps(record, allow_nan=False, separators=(",", ":")))

    def alignment_snapshot(self, simulation):
        report = simulation["alignment"]
        report["aim"] = self.aim
        report["bounds"] = asdict(self.mission.profile)
        report["output"] = "SIMULATED"
        sample = report["sample"]
        if sample is not None:
            x, y = self.aim["active_reference"]
            center = (x + sample["x"], y + sample["y"])
            report["target_center"] = center
            if self.payload.selected == QUAD:
                report["individual_comparison"] = [
                    [round(center[0] - nx, 2), round(center[1] - ny, 2)]
                    for nx, ny in self.aim["nozzles"]
                ]
        return report

    def snapshot(self):
        with self.lock:
            now = monotonic()
            runtime = self.runtime.snapshot(now)
            sim = self.mission.snapshot()
            self.alignment_snapshot(sim)
            payload = self.payload.snapshot()
            mode, input_kind = self.mode, self.input_kind
            target = self.track.current if self.runtime.detection else None
            if target and not 0 <= now - target["captured"] <= OBSERVATION_MAX_AGE:
                target = None
        flight = dict(runtime["sensors"].pop("flight", {}))
        heartbeat_age = now - flight["heartbeat_at"] if "heartbeat_at" in flight else None
        flight_connected = heartbeat_age is not None and 0 <= heartbeat_age < 3
        if not flight_connected:
            for key in ("mode", "armed", "version", "family", "landed_state"):
                flight.pop(key, None)
        if now - flight.get("landed_at", -10) >= 3:
            flight.pop("landed_state", None)
        if now - flight.get("estimator_at", -10) >= 3:
            flight.pop("estimator_flags", None)
        if now - flight.get("battery_at", -10) >= 3:
            flight.pop("battery_voltage_v", None)
        range_status = runtime["sensors"].pop("range", {})
        range_valid = bool(range_status.get("valid")) and 0 <= now - range_status["received"] < 0.5
        output_reason = {
            "VIDEO_CAPTURE": "VIDEO_CAPTURE_OUTPUT_BLOCKED",
            "DRY_RUN": "DRY_RUN_OUTPUT_BLOCKED",
        }.get(mode, "LIVE_OUTPUT_DISABLED")
        reasons = ["LIVE_OUTPUT_DISABLED", "CALIBRATION_NOT_VERIFIED", "PAYLOAD_FIT_UNVERIFIED"]
        if output_reason != "LIVE_OUTPUT_DISABLED":
            reasons.append(output_reason)
        if not payload["mount_confirmed"]:
            reasons.append("PROFILE_NOT_CONFIRMED")
        if payload["selected_profile"] == QUAD:
            reasons.append("COMMON_VALVE_NO_INDIVIDUAL_CONTROL")
        if target and not target["valid"]:
            reasons.append("TARGET_SHAPE_UNCERTAIN")
        return {
            "session_id": self.session_id,
            "operating_mode": mode, "dry_run_input": input_kind, "live_available": False,
            "ai_flight_control": {"enabled": False, "reason": output_reason},
            "runtime": runtime, "simulation": sim, "payload": payload, "target": target,
            "flight": {**flight, "mode": flight.get("mode"), "connected": flight_connected,
                       "heartbeat_age_ms": round(heartbeat_age * 1000) if heartbeat_age is not None else None,
                       "authority": "READ_ONLY" if flight_connected else "UNAVAILABLE"},
            "vio": {"valid": False, "reason": "NOT_VERIFIED"},
            "navigation_health": {"ready": False, "reasons": ["VIO_NOT_READY"] +
                                  ([] if flight_connected else ["FC_LINK_LOST"]) +
                                  ([] if range_valid else ["RANGE_INVALID"])},
            "range": {**range_status, "valid": range_valid,
                      "meters": range_status.get("meters") if range_valid else None,
                      "age_ms": round((now - range_status["received"]) * 1000) if "received" in range_status else None},
            "spray": {"permitted": False, "active": False},
            "payload_work": {"compatibility": "UNVERIFIED", "physical_state": "UNKNOWN",
                             "reasons": reasons, "pump": "MANUAL_UNVERIFIED",
                             "followup_candidate": bool(payload["selected_profile"] == QUAD and target
                                                        and target["valid"] and target["shape"] == "VERTICAL")},
        }

    def settings_guard(self, now):
        if self.mission.owner is not None:
            raise RuntimeError("MISSION_ACTIVE")
        flight = self.runtime.sensor_status("flight")
        if flight.get("armed") or flight.get("landed_state") in (2, 3, 4):
            raise RuntimeError("FLIGHT_CONFIG_LOCKED")
        if flight and not 0 <= now - flight.get("heartbeat_at", -10) < 3:
            raise RuntimeError("FLIGHT_CONFIG_LOCKED")

    def calibration(self, action, data, now):
        if action in ("apply", "save"):
            self.settings_guard(now)
            self.payload.check_version(data.get("version"))
        if action == "save":
            if set(data) != {"version"}:
                raise ValueError("CONFIG_FIELDS_INVALID")
            self.payload.save()
            self.runtime.log("CALIBRATION_SAVED", session_id=self.session_id, version=self.payload.version,
                             profile_id=self.payload.selected)
            return self.payload.snapshot()
        profile_id = data.pop("profile_id", None)
        if profile_id not in PROFILES:
            raise ValueError("PAYLOAD_PROFILE_INVALID")
        confirmed = data.pop("mount_confirmed", False)
        data.pop("version", None)
        if type(confirmed) is not bool:
            raise ValueError("MOUNT_CONFIRMATION_INVALID")
        current = self.payload.active[profile_id]
        proposed = Calibration.parse(profile_id, data, current.alignment)
        if action == "preview":
            return proposed.aim(profile_id, self.payload.version)
        self.payload.active[profile_id] = proposed
        self.payload.selected = profile_id
        self.payload.confirmed = confirmed
        self.payload.version += 1
        self.update_aim()
        self.mission.profile = proposed.alignment
        self.mission.alignment = Alignment(self.mission.profile)
        self.runtime.log("CALIBRATION_APPLIED", session_id=self.session_id, version=self.payload.version,
                         profile_id=profile_id, confirmed=confirmed, aim=self.aim)
        return self.payload.snapshot()

    @staticmethod
    def uuid(value):
        try:
            return str(UUID(value))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("INVALID_REQUEST_ID") from None

    def command(self, path, payload):
        with self.lock:
            now = monotonic()
            if payload.get("session_id") != self.session_id:
                raise RuntimeError("SESSION_STALE")
            if path == "/api/v1/mode":
                mode, input_kind = payload.get("mode"), payload.get("input", "SYNTHETIC")
                if mode == "LIVE":
                    raise RuntimeError("LIVE_OUTPUT_DISABLED")
                if not isinstance(mode, str) or mode not in OPERATING_MODES or input_kind not in ("SYNTHETIC", "RGB"):
                    raise ValueError("OPERATING_MODE_INVALID")
                if (mode, input_kind) != (self.mode, self.input_kind):
                    reason = "VIDEO_CAPTURE_OUTPUT_BLOCKED" if mode == "VIDEO_CAPTURE" else "MODE_CHANGED"
                    self.mission.release(now, reason)
                    self.mission.fault = None
                    self.mode, self.input_kind = mode, input_kind
                    self.track.reset()
                    self.capture_floor = now
                    self.runtime.log("OPERATING_MODE_CHANGED", session_id=self.session_id, mode=mode, input=input_kind)
                return 200, {"mode": self.mode, "input": self.input_kind, "live_available": False}
            self.advance(now)
            if path in ("/api/v1/calibration/nozzle/preview", "/api/v1/calibration/nozzle/apply",
                        "/api/v1/calibration/nozzle/save"):
                settings = {key: value for key, value in payload.items() if key != "session_id"}
                return 200, self.calibration(path.rsplit("/", 1)[1], settings, now)
            if path == "/api/v1/config/alignment":
                self.settings_guard(now)
                changes = {key: value for key, value in payload.items()
                           if key not in ("session_id", "config_version")}
                # The earlier endpoint used just the alignment version. New clients include
                # the global version so a profile switch cannot apply a stale edit.
                if "config_version" in payload:
                    self.payload.check_version(payload["config_version"])
                elif self.payload.selected != PROFILES[0] or self.payload.version != self.mission.profile.version:
                    raise RuntimeError("CONFIG_VERSION_MISMATCH")
                profile = self.mission.configure(changes, lambda value: self.save_profile(
                    value, persist="config_version" not in payload))
                self.runtime.log("SIMULATION_PROFILE_UPDATED", version=profile["version"])
                return 200, profile
            if path == "/api/v1/simulation/heartbeat":
                owner = self.uuid(payload.get("client_id"))
                if self.mode == "DRY_RUN":
                    self.mission.heartbeat(owner, now)
                return 200, {"ok": True}
            if path == "/api/v1/simulation/fault":
                if self.mode != "DRY_RUN":
                    raise RuntimeError("DRY_RUN_REQUIRED")
                fault = payload.get("fault")
                if fault is not None and (not isinstance(fault, str) or fault not in FAULTS):
                    raise ValueError("INVALID_SIMULATION_FAULT")
                self.mission.fault = fault
                if fault in ("MODE_REJECTED", "MODE_TIMEOUT") and self.mission.mode == "SIMULATED_EXTERNAL":
                    self.mission.release(now, fault, fault=True)
                self.mission.tick(now)
                self.runtime.log("SIMULATION_FAULT_SET", reason=fault)
                return 200, self.mission.snapshot()
            prefix = "/api/v1/"
            actions = {"detection/enable", "detection/disable", "mission/enable", "mission/disable"}
            action = path[len(prefix):] if path.startswith(prefix) else ""
            if action not in actions:
                return 404, {"error": "NOT_FOUND"}
            if action == "mission/enable" and self.mode == "VIDEO_CAPTURE":
                raise RuntimeError("VIDEO_CAPTURE_OUTPUT_BLOCKED")
            request_id = self.uuid(payload.get("request_id"))
            client_id = self.uuid(payload.get("client_id"))
            previous = self.operations.get(request_id)
            if previous:
                if previous["action"] != action or previous["client_id"] != client_id:
                    raise RuntimeError("REQUEST_ID_CONFLICT")
                return self.operation_response(previous)
            op = {"id": request_id, "client_id": client_id,
                  "action": action, "status": "APPROVED", "reason": "APPLIED"}
            if action == "mission/enable":
                if self.mode != "DRY_RUN":
                    raise RuntimeError("DRY_RUN_REQUIRED")
                if not self.runtime.detection:
                    raise RuntimeError("DETECTION_DISABLED")
                self.mission.request(client_id, op, now)
                self.capture_floor = now
                self.mission.tick(now)
            elif action == "mission/disable":
                self.mission.release(now)
            else:
                enable = action == "detection/enable"
                self.runtime.set_detection(enable)
                if not enable:
                    self.track.reset()
                if not enable and self.mission.owner:
                    self.mission.release(now, "DETECTION_OFF")
            self.runtime.log("OPERATOR_REQUEST", action=action, request_id=request_id)
            self.operations[request_id] = op
            if len(self.operations) > 100:
                self.operations.popitem(last=False)
            return self.operation_response(op)

    @staticmethod
    def operation_response(op):
        public = {key: value for key, value in op.items() if key != "client_id"}
        return (HTTPStatus.ACCEPTED if op["status"] == "PENDING" else HTTPStatus.OK), public


class HTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, port, controller):
        super().__init__(("127.0.0.1", port), Handler)
        self.controller = controller


class Handler(BaseHTTPRequestHandler):
    server_version = "WeMeet"
    sys_version = ""
    timeout = 5

    @property
    def controller(self):
        return self.server.controller

    def respond(self, status, data, content_type, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' blob:; "
                         "frame-ancestors 'none'; base-uri 'none'; object-src 'none'")
        for key, value in (headers or {}).items():
            self.send_header(key, str(value))
        self.end_headers()
        if data:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                return False
        return True

    def json(self, status, payload):
        self.respond(status, json.dumps(payload, ensure_ascii=False, allow_nan=False).encode(),
                     "application/json; charset=utf-8")

    def host_allowed(self):
        host = self.headers.get("Host")
        # Permit SSH local forwarding to a different local port.
        for name in ("127.0.0.1", "localhost"):
            if host == name:
                return True
            if host and host.startswith(name + ":"):
                port = host[len(name) + 1:]
                return port.isascii() and port.isdecimal() and 0 < int(port) <= 65535
        return False

    def do_GET(self):
        if not self.host_allowed():
            return self.json(403, {"error": "LOOPBACK_REQUIRED"})
        url = urlsplit(self.path)
        path = url.path
        assets = {
            "/": ("index.html", "text/html; charset=utf-8"),
            "/app.js": ("app.js", "application/javascript; charset=utf-8"),
            "/style.css": ("style.css", "text/css; charset=utf-8"),
            "/ssaksseul-air.webp": ("ssaksseul-air.webp", "image/webp"),
        }
        if path in assets:
            file, mime = assets[path]
            return self.respond(200, (HERE / "web" / file).read_bytes(), mime)
        if path == "/api/v1/status":
            return self.json(200, self.controller.snapshot())
        if path == "/api/v1/config/alignment":
            with self.controller.lock:
                profile = asdict(self.controller.mission.profile)
            return self.json(200, profile)
        if path in ("/api/v1/payload/profiles", "/api/v1/calibration/nozzle"):
            with self.controller.lock:
                payload = self.controller.payload.snapshot()
            return self.json(200, payload)
        if path == "/api/v1/hardware/status":
            snapshot = self.controller.snapshot()
            keys = ("flight", "vio", "range", "payload_work")
            return self.json(200, {**{key: snapshot[key] for key in keys},
                                   "sensors": snapshot["runtime"]["sensors"]})
        if path == "/api/v1/simulation/comparison":
            with self.controller.lock:
                results = compare(profile=self.controller.mission.profile,
                                  reference=self.controller.aim["active_reference"])
            return self.json(200, results)
        if path.startswith("/api/v1/operations/"):
            request_id = path.rsplit("/", 1)[-1]
            with self.controller.lock:
                op = self.controller.operations.get(request_id)
                response = self.controller.operation_response(op) if op else (404, {"error": "NOT_FOUND"})
            return self.json(*response)
        if path.startswith("/api/v1/video/"):
            name = path.rsplit("/", 1)[-1]
            requested = parse_qs(url.query).get("id", [None])[0]
            try:
                frame_id = int(requested) if requested is not None else None
            except ValueError:
                return self.json(400, {"error": "INVALID_FRAME_ID"})
            preview = self.controller.runtime.preview_for(name, monotonic(), frame_id) if name in PREVIEWS else None
            if preview:
                sent = self.respond(200, preview.jpeg, "image/jpeg", {"X-Frame-Id": preview.metadata["id"]})
                if sent:
                    self.controller.runtime.delivered(name, preview.metadata, monotonic())
                return
        return self.json(404, {"error": "NOT_FOUND"})

    def mutate(self, method):
        if not self.host_allowed() or self.headers.get("Origin") != "http://" + self.headers["Host"]:
            return self.json(403, {"error": "SAME_ORIGIN_REQUIRED"})
        if self.headers.get_content_type() != "application/json":
            return self.json(415, {"error": "JSON_REQUIRED"})
        path = urlsplit(self.path).path
        if (method == "PATCH") != (path == "/api/v1/config/alignment"):
            return self.json(405, {"error": "METHOD_NOT_ALLOWED"})
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 4096:
                return self.json(413, {"error": "INVALID_BODY_SIZE"})
            payload = json.loads(self.rfile.read(length))
            if not isinstance(payload, dict):
                raise ValueError("JSON_OBJECT_REQUIRED")
            code, response = self.controller.command(path, payload)
        except (ValueError, UnicodeError) as exc:
            code, response = 400, {"error": str(exc)}
        except RuntimeError as exc:
            code, response = 409, {"error": str(exc)}
        self.json(code, response)

    def do_POST(self):
        self.mutate("POST")

    def do_PATCH(self):
        self.mutate("PATCH")

    def log_message(self, *_args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", default="oak", metavar="oak|FILE", help="OAK (default), image or video replay")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--profile-store", type=Path, help="Persist the simulation calibration and alignment profiles")
    parser.add_argument("--log-file", type=Path, help="Write bounded operator and diagnostic event logs")
    parser.add_argument("--mavlink-port", type=int, help="Receive forwarded MAVLink UDP HEARTBEAT on loopback")
    parser.add_argument("--mavlink-system", type=int, default=1)
    parser.add_argument("--tf-luna", metavar="TTY", help="Read a configured TF-Luna serial device")
    parser.add_argument("--tf-baud", type=int, default=115200)
    parser.add_argument("--tf-checksum", action="store_true", help="Require TF-Luna checksum when enabled on sensor")
    offline = parser.add_mutually_exclusive_group()
    offline.add_argument("--compare", action="store_true", help="Run the synthetic alignment comparison and exit")
    offline.add_argument("--replay-observations", type=Path, help="Compare policies on a JSONL observation segment and exit")
    parser.add_argument("--record-observations", type=Path, help="Opt in to bounded Dry Run geometry logs without images")
    args = parser.parse_args()
    if args.compare or args.replay_observations:
        settings = PayloadSettings(args.profile_store, lambda event, **detail: logging.warning("%s %s", event, detail))
        profile = settings.active[settings.selected].alignment
        reference = settings.snapshot()["aim"]["active_reference"]
        try:
            result = compare_recording(args.replay_observations, profile, reference) if args.replay_observations else compare(
                profile=profile, reference=reference)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            parser.error(f"Invalid observation recording: {exc}")
        print(json.dumps(result, indent=2))
        return
    if args.source != "oak" and not Path(args.source).is_file():
        parser.error(f"Source file does not exist: {args.source}")
    if not 0 <= args.port <= 65535:
        parser.error("--port must be in 0..65535")
    if args.mavlink_port is not None and not 1 <= args.mavlink_port <= 65535:
        parser.error("--mavlink-port must be in 1..65535")
    if not 1 <= args.mavlink_system <= 255:
        parser.error("--mavlink-system must be in 1..255")
    if args.tf_baud <= 0 or (args.tf_luna and not str(Path(args.tf_luna).resolve()).startswith("/dev/")):
        parser.error("TF-Luna requires a serial path under /dev and a positive baud rate")
    readers = []
    if args.mavlink_port is not None:
        readers.append(("flight", mavlink_receiver, (args.mavlink_port, args.mavlink_system)))
    if args.tf_luna:
        readers.append(("range", tfluna_receiver, (args.tf_luna, args.tf_baud, args.tf_checksum)))
    logging.Formatter.converter = gmtime
    handlers = [logging.StreamHandler()]
    if args.log_file:
        args.log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(args.log_file, maxBytes=2_000_000, backupCount=2, encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s UTC %(levelname)s %(message)s",
                        handlers=handlers)
    recorder = recorder_handler = None
    if args.record_observations:
        if any(path is not None and path.resolve() == args.record_observations.resolve()
               for path in (args.profile_store, args.log_file, CHECKPOINT)):
            parser.error("--record-observations requires its own file")
        recorder, recorder_handler = open_recorder(args.record_observations)
    runtime = Runtime(args.source, CHECKPOINT)
    controller = Controller(runtime, args.profile_store, recorder)
    with HTTPServer(args.port, controller) as server:
        checkpoint_hash = None
        if CHECKPOINT.is_file():
            digest = sha256()
            with CHECKPOINT.open("rb") as model_file:
                for chunk in iter(lambda: model_file.read(1024 * 1024), b""):
                    digest.update(chunk)
            checkpoint_hash = digest.hexdigest()
        runtime.log("RUNTIME_STARTED", session_id=controller.session_id,
                    profile_version=controller.mission.profile.version, checkpoint_sha256=checkpoint_hash)
        runtime.start(readers)
        monitor = Thread(target=controller.tick, name="simulation", daemon=True)
        monitor.start()
        signal.signal(signal.SIGTERM, lambda *_: Thread(target=server.shutdown, daemon=True).start())
        logging.info("Dashboard Local URL http://127.0.0.1:%s", server.server_port)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            runtime.close()
            monitor.join(timeout=1)
            if recorder_handler:
                recorder_handler.close()


if __name__ == "__main__":
    main()
