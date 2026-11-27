"""Loopback dashboard for GPU perception and an isolated mission simulation."""
import argparse
import json
import logging
import signal
import tempfile
from collections import OrderedDict
from dataclasses import asdict
from hashlib import sha256
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Lock, Thread
from time import gmtime, monotonic
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

from mission import Mission, Profile, compare
from runtime import Runtime
from telemetry import mavlink_receiver, tfluna_receiver

HERE = Path(__file__).resolve().parent
CHECKPOINT = HERE.parent / "we-meet cv모델 최종.pt"
PREVIEWS = {"rgb", "overlay", "left", "right", "depth"}
FAULTS = {"MODE_REJECTED", "PILOT_OVERRIDE", "TARGET_STALE",
          "RANGE_INVALID", "VIO_NOT_READY", "FC_LINK_LOST"}


class Controller:
    def __init__(self, runtime, profile_store=None):
        self.runtime = runtime
        self.lock = Lock()
        self.profile_store = profile_store
        self.mission = Mission(self.load_profile())
        self.session_id = str(uuid4())
        self.operations = OrderedDict()

    def load_profile(self):
        if self.profile_store is None:
            return None
        try:
            raw = json.loads(self.profile_store.read_text())
            version = raw.pop("version")
            if type(version) is not int or version < 1:
                raise ValueError("invalid saved version")
            return Profile(version=version - 1).update({**raw, "version": version - 1})
        except FileNotFoundError:
            return None
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            self.runtime.log("SIMULATION_PROFILE_LOAD_ERROR", reason=str(exc))
            return None

    def save_profile(self, profile):
        if self.profile_store is None:
            return
        path = self.profile_store
        temporary = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
                temporary = Path(file.name)
                json.dump(asdict(profile), file, indent=2)
                file.write("\n")
            temporary.replace(path)
        except OSError as exc:
            self.runtime.log("SIMULATION_PROFILE_WRITE_ERROR", reason=str(exc))
            raise RuntimeError("CONFIG_SAVE_FAILED") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def tick(self):
        previous = None
        while not self.runtime.stop_event.wait(0.05):
            with self.lock:
                self.mission.tick(monotonic())
                state = (self.mission.state, self.mission.reason)
            if state != previous:
                self.runtime.log("SIMULATION_STATE", state=state[0], reason=state[1])
                previous = state

    def snapshot(self):
        with self.lock:
            sim = self.mission.snapshot()
        now = monotonic()
        runtime = self.runtime.snapshot(now)
        flight = dict(runtime["sensors"].pop("flight", {}))
        flight_connected = 0 <= now - flight.get("heartbeat_at", -10) < 3
        if not flight_connected:
            flight.pop("mode", None)
            flight.pop("armed", None)
        if now - flight.get("estimator_at", -10) >= 3:
            flight.pop("estimator_flags", None)
        range_status = runtime["sensors"].pop("range", {})
        range_valid = bool(range_status.get("valid")) and now - range_status["received"] < 0.5
        return {
            "session_id": self.session_id,
            "runtime": runtime,
            "simulation": sim,
            "flight": {**flight, "mode": flight.get("mode"), "connected": flight_connected,
                       "authority": "READ_ONLY" if flight_connected else "UNAVAILABLE"},
            "vio": {"valid": False, "reason": "NOT_VERIFIED"},
            "range": {**range_status, "valid": range_valid,
                      "meters": range_status.get("meters") if range_valid else None},
            "spray": {"permitted": False, "active": False},
        }

    @staticmethod
    def uuid(value):
        try:
            return str(UUID(value))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("INVALID_REQUEST_ID") from None

    def command(self, path, payload):
        with self.lock:
            now = monotonic()
            self.mission.tick(now)
            if payload.get("session_id") != self.session_id:
                raise RuntimeError("SESSION_STALE")
            if path == "/api/v1/config/alignment":
                changes = {key: value for key, value in payload.items() if key != "session_id"}
                profile = self.mission.configure(changes, self.save_profile)
                self.runtime.log("SIMULATION_PROFILE_UPDATED", version=profile["version"])
                return 200, profile
            if path == "/api/v1/simulation/heartbeat":
                self.mission.heartbeat(self.uuid(payload.get("client_id")), now)
                return 200, {"ok": True}
            if path == "/api/v1/simulation/fault":
                fault = payload.get("fault")
                if fault is not None and (not isinstance(fault, str) or fault not in FAULTS):
                    raise ValueError("INVALID_SIMULATION_FAULT")
                self.mission.fault = fault
                if fault == "MODE_REJECTED" and self.mission.mode == "SIMULATED_EXTERNAL":
                    self.mission.release(now, fault, fault=True)
                self.mission.tick(now)
                self.runtime.log("SIMULATION_FAULT_SET", reason=fault)
                return 200, self.mission.snapshot()
            prefix = "/api/v1/"
            actions = {"detection/enable", "detection/disable", "mission/enable", "mission/disable"}
            action = path[len(prefix):] if path.startswith(prefix) else ""
            if action not in actions:
                return 404, {"error": "NOT_FOUND"}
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
                if not self.runtime.detection:
                    raise RuntimeError("DETECTION_DISABLED")
                self.mission.request(client_id, op, now)
                self.mission.tick(now)
            elif action == "mission/disable":
                self.mission.release(now)
            else:
                enable = action == "detection/enable"
                self.runtime.set_detection(enable)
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
                pass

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
            "/": ("index.html", "text/html"),
            "/app.js": ("app.js", "application/javascript"),
            "/style.css": ("style.css", "text/css"),
        }
        if path in assets:
            file, mime = assets[path]
            return self.respond(200, (HERE / "web" / file).read_bytes(), mime + "; charset=utf-8")
        if path == "/api/v1/status":
            return self.json(200, self.controller.snapshot())
        if path == "/api/v1/config/alignment":
            with self.controller.lock:
                profile = asdict(self.controller.mission.profile)
            return self.json(200, profile)
        if path == "/api/v1/simulation/comparison":
            return self.json(200, compare())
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
                return self.respond(200, preview.jpeg, "image/jpeg", {"X-Frame-Id": preview.metadata["id"]})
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
    parser.add_argument("--profile-store", type=Path, help="Persist the simulation alignment profile")
    parser.add_argument("--log-file", type=Path, help="Write bounded operator and diagnostic event logs")
    parser.add_argument("--mavlink-port", type=int, help="Receive forwarded MAVLink UDP HEARTBEAT on loopback")
    parser.add_argument("--mavlink-system", type=int, default=1)
    parser.add_argument("--tf-luna", metavar="TTY", help="Read a configured TF-Luna serial device")
    parser.add_argument("--tf-baud", type=int, default=115200)
    parser.add_argument("--tf-checksum", action="store_true", help="Require TF-Luna checksum when enabled on sensor")
    parser.add_argument("--compare", action="store_true", help="Run the synthetic alignment comparison and exit")
    args = parser.parse_args()
    if args.compare:
        print(json.dumps(compare(), indent=2))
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
    runtime = Runtime(args.source, CHECKPOINT)
    controller = Controller(runtime, args.profile_store)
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


if __name__ == "__main__":
    main()
