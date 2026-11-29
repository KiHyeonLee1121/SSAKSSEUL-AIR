import json
import socket
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import depthai
import numpy as np
from pymavlink.dialects.v20 import ardupilotmega as mav

from app import Controller, HTTPServer
from camera import build_pipeline
from mission import Alignment, Mission, Profile, Sample, compare
from payload import Calibration, DetectionTrack, QUAD, SINGLE, bbox_details
from replay import compare_recording
from runtime import Preview, Runtime, mask_centers
from telemetry import TFLunaDecoder, mavlink_receiver


def advance(mission, now=10):
    operation = {"status": "PENDING"}
    mission.request("owner", operation, now)
    mission.tick(now)
    mission.tick(now + 0.8)
    return operation


class AlignmentTests(unittest.TestCase):
    def test_relaxed_example_reaches_alignment_earlier(self):
        results = compare()["results"]
        self.assertEqual(results["strict_example"]["first_aligned_sec"], 2.0)
        self.assertEqual(results["relaxed_proposal"]["first_aligned_sec"], 1.0)

    def test_duplicate_frames_and_new_targets(self):
        alignment = Alignment(Profile())
        sample = Sample(1, 10, "A", 0, 0, 0.1)
        for _ in range(15):
            self.assertFalse(alignment.observe(sample, 10))
        self.assertEqual(alignment.snapshot()["sample_count"], 1)
        for frame in range(2, 11):
            alignment.observe(replace(sample, frame_id=frame, captured=10 + frame / 100), 10.3)
        self.assertTrue(alignment.aligned)
        self.assertFalse(alignment.observe(
            replace(sample, frame_id=11, captured=10.3, target_id="B"), 10.3))
        self.assertEqual(alignment.snapshot()["sample_count"], 1)

    def test_stale_or_missing_observation_discards_alignment(self):
        alignment = Alignment(Profile(method="continuous_duration"))
        first = Sample(1, 10, "A", 0, 0, 0.1)
        alignment.observe(first, 10)
        self.assertTrue(alignment.observe(replace(first, frame_id=2, captured=10.4), 10.4))
        self.assertFalse(alignment.observe(first, 11))
        self.assertFalse(alignment.observe(replace(first, frame_id=3), 11))
        self.assertEqual(alignment.reason, "TARGET_STALE")

    def test_hysteresis_does_not_override_range(self):
        alignment = Alignment(Profile(method="continuous_duration"))
        good = Sample(1, 10, "A", 0, 0, 0)
        alignment.observe(good, 10)
        alignment.observe(replace(good, frame_id=2, captured=10.4), 10.4)
        self.assertTrue(alignment.observe(replace(good, frame_id=3, captured=10.5, x=130), 10.5))
        self.assertFalse(alignment.observe(
            replace(good, frame_id=4, captured=10.6, x=130, distance_error=0.5), 10.6))

    def test_settings_validation_and_optimistic_conflict(self):
        profile = Profile()
        self.assertEqual(profile.update({"version": 1, "enter_x": 105}).version, 2)
        with self.assertRaisesRegex(ValueError, "CONFIG_EXIT_MUST_EXCEED_ENTER"):
            profile.update({"version": 1, "enter_x": 151})
        with self.assertRaisesRegex(RuntimeError, "CONFIG_VERSION_MISMATCH"):
            profile.update({"version": 0, "enter_x": 100})


class MissionTests(unittest.TestCase):
    def test_pending_until_mode_feedback(self):
        mission = Mission()
        operation = {"status": "PENDING"}
        mission.request("owner", operation, 10)
        self.assertEqual(mission.mode, "MANUAL")
        mission.tick(10.1)
        self.assertEqual(mission.state, "MODE_PENDING")
        self.assertEqual(operation["status"], "PENDING")
        mission.tick(11)
        self.assertEqual(operation["status"], "APPROVED")
        self.assertEqual(mission.state, "TRACK_ALIGN")

    def test_mode_rejection_and_no_auto_reacquire(self):
        mission = Mission()
        mission.fault = "MODE_REJECTED"
        operation = advance(mission)
        self.assertEqual(operation["status"], "REJECTED")
        self.assertIsNone(mission.owner)
        mission.fault = None
        mission.tick(13)
        self.assertEqual(mission.state, "FAULT")

    def test_pilot_override_and_expired_lease(self):
        for fault in ("PILOT_OVERRIDE", "RANGE_INVALID", "VIO_NOT_READY", "FC_LINK_LOST"):
            with self.subTest(fault=fault):
                mission = Mission()
                advance(mission)
                mission.fault = fault
                mission.tick(11)
                self.assertEqual(mission.mode, "MANUAL")
                self.assertEqual(mission.reason, fault)
        mission = Mission()
        advance(mission)
        mission.heartbeat("wrong-tab", 17)
        mission.tick(18.1)
        self.assertEqual(mission.reason, "SESSION_EXPIRED")

    def test_profile_persists_without_mission_state(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "simulation.json"
            runtime = Runtime("oak", Path("/unused"))
            controller = Controller(runtime, path)
            updated = controller.mission.configure({"version": 1, "enter_x": 104},
                                                   controller.save_profile)
            advance(controller.mission)
            resumed = Controller(runtime, path)
            self.assertEqual(resumed.mission.profile.version, updated["version"])
            self.assertEqual(resumed.mission.profile.enter_x, 104)
            self.assertEqual(resumed.mission.state, "STANDBY")
            self.assertNotEqual(resumed.session_id, controller.session_id)


class InputTests(unittest.TestCase):
    def test_mask_center_weights_pixels_and_excludes_padding(self):
        from ultralytics.engine.results import Masks

        masks = np.zeros((2, 8, 8), dtype=np.uint8)
        masks[0, 2, 1] = masks[0, 3, 1] = masks[0, 3, 2] = 1
        masks[:, 0, 7] = 1
        self.assertEqual(mask_centers(Masks(masks, (4, 8))), [[1.8, 1.2], None])
        self.assertEqual(mask_centers(None), [])

    def test_box_local_mask_center_includes_crop_offset(self):
        from ultralytics.engine.results import Masks

        pixels = np.array([[[1, 1], [1, 0]]], dtype=np.uint8)
        rois = np.array([[4, 3, 6, 5, 0, 0]])
        mask = Masks((rois, [pixels], (8, 8)), (4, 8))
        self.assertEqual(mask_centers(mask), [[4.8, 1.8]])

    def test_camera_nodes_build_with_and_without_imu(self):
        sock = depthai.CameraBoardSocket
        pipeline, streams = build_pipeline(depthai, {sock.CAM_A}, None)
        self.assertEqual(streams, ["rgb"])
        self.assertEqual(len(pipeline.getAllNodes()), 2)
        _, streams = build_pipeline(depthai, {sock.CAM_A, sock.CAM_B, sock.CAM_C}, "BNO086")
        self.assertEqual(streams, ["rgb", "left", "right", "depth", "imu"])

    def test_exact_preview_lookup_and_expiry(self):
        runtime = Runtime("oak", Path("/unused"))
        frame = np.zeros((16, 16, 3), dtype=np.uint8)
        metadata = {"sequence": 1, "timestamp_s": 0, "clock": "oak_device"}
        runtime.publish("rgb", frame, metadata)
        runtime.publish("rgb", frame, {**metadata, "sequence": 2})
        now = monotonic()
        self.assertEqual(runtime.preview_for("rgb", now, 1).metadata["sequence"], 1)
        self.assertEqual(runtime.preview_for("rgb", now).metadata["sequence"], 2)
        self.assertIsNone(runtime.preview_for("rgb", now + 1.51, 1))

    def test_range_parser_fragmented_checksum_and_signal(self):
        packet = b"\x59\x59\x7d\x00\x80\x00\x00\x00"
        packet += bytes([sum(packet) & 255])
        decoder = TFLunaDecoder(require_checksum=True)
        self.assertEqual(list(decoder.feed(b"junk" + packet[:4])), [])
        self.assertEqual(list(decoder.feed(packet[4:]))[0]["meters"], 1.25)
        self.assertEqual(list(decoder.feed(packet[:-1] + b"\x00")), [])
        weak = b"\x59\x59\x7d\x00\x01\x00\x00\x00\x00"
        self.assertFalse(list(TFLunaDecoder().feed(weak))[0]["valid"])

    def test_mock_mavlink_receive_without_transmit(self):
        stop = Event()
        received = Event()
        result = {}
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reserve:
            reserve.bind(("127.0.0.1", 0))
            port = reserve.getsockname()[1]

        def publish(name, payload):
            result[name] = dict(payload)
            received.set()

        thread = Thread(target=mavlink_receiver, args=(stop, publish, port, 42), daemon=True)
        thread.start()
        try:
            parser = mav.MAVLink(None, srcSystem=42, srcComponent=mav.MAV_COMP_ID_AUTOPILOT1)
            packet = mav.MAVLink_heartbeat_message(mav.MAV_TYPE_QUADROTOR,
                mav.MAV_AUTOPILOT_ARDUPILOTMEGA, mav.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED,
                5, mav.MAV_STATE_ACTIVE, 3).pack(parser)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                for _ in range(20):
                    sender.sendto(packet, ("127.0.0.1", port))
                    if received.wait(0.05):
                        break
                self.assertTrue(received.is_set())
                self.assertEqual(result["flight"]["mode"], "LOITER")
                self.assertEqual(result["flight"]["family"], "ArduPilot")
                sender.settimeout(0.05)
                with self.assertRaises(TimeoutError):
                    sender.recv(1024)
        finally:
            stop.set()
            thread.join(1)


class APITests(unittest.TestCase):
    def setUp(self):
        self.runtime = Runtime("oak", Path("/unused"))
        self.controller = Controller(self.runtime)
        self.server = HTTPServer(0, self.controller)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        self.thread.start()
        self.address = f"http://127.0.0.1:{self.server.server_port}"
        self.command = {"session_id": self.controller.session_id, "client_id": str(uuid4()),
                        "request_id": str(uuid4())}

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def fetch(self, path, method="GET", data=None, origin=None):
        request = Request(self.address + "/api/v1/" + path, method=method)
        if data is not None:
            request.data = json.dumps(data).encode()
            request.add_header("Content-Type", "application/json")
            request.add_header("Origin", origin or self.address)
        try:
            with urlopen(request, timeout=2) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            with error:
                return error.code, json.load(error)

    def dry_run(self, input_kind="SYNTHETIC"):
        self.assertEqual(self.fetch("mode", "POST", {**self.command, "mode": "DRY_RUN", "input": input_kind})[0], 200)

    def test_command_deduplication_and_no_live_authority(self):
        self.assertEqual(self.fetch("mission/enable", "POST", self.command), (409, {"error": "DRY_RUN_REQUIRED"}))
        self.assertEqual(self.fetch("mode", "POST", {**self.command, "mode": "LIVE"}),
                         (409, {"error": "LIVE_OUTPUT_DISABLED"}))
        self.dry_run()
        response = self.fetch("mission/enable", "POST", self.command)
        self.assertEqual(response[0], 202)
        self.assertEqual(response, self.fetch("mission/enable", "POST", self.command))
        self.assertEqual(self.fetch("mission/disable", "POST", self.command)[1]["error"],
                         "REQUEST_ID_CONFLICT")
        _, state = self.fetch("status")
        self.assertFalse(state["flight"]["connected"])
        self.assertFalse(state["spray"]["permitted"])
        self.assertEqual(state["simulation"]["mode"], "MANUAL")

    def test_stale_session_and_foreign_origin(self):
        response = self.fetch("detection/disable", "POST", self.command, origin="http://example.invalid")
        self.assertEqual(response, (403, {"error": "SAME_ORIGIN_REQUIRED"}))
        response = self.fetch("detection/disable", "POST", {**self.command, "session_id": str(uuid4())})
        self.assertEqual(response, (409, {"error": "SESSION_STALE"}))
        self.assertTrue(self.runtime.detection)

    def test_detection_off_releases_simulation_and_rejects_new_request(self):
        self.dry_run()
        self.fetch("mission/enable", "POST", self.command)
        request = {**self.command, "request_id": str(uuid4())}
        self.assertEqual(self.fetch("detection/disable", "POST", request)[0], 200)
        _, state = self.fetch("status")
        self.assertEqual(state["simulation"]["state"], "STANDBY")
        self.assertEqual(state["simulation"]["reason"], "DETECTION_OFF")
        request["request_id"] = str(uuid4())
        self.assertEqual(self.fetch("mission/enable", "POST", request),
                         (409, {"error": "DETECTION_DISABLED"}))

    def test_video_capture_keeps_overlay_and_cancels_simulated_control(self):
        self.dry_run()
        self.assertEqual(self.fetch("mission/enable", "POST", self.command)[0], 202)
        self.controller.advance(monotonic() + 0.8)
        self.assertEqual(self.fetch("status")[1]["simulation"]["mode"], "SIMULATED_EXTERNAL")

        received = monotonic()
        frame = {"id": 17, "received": received, "width": 640, "height": 360,
                 "detections": [{"bbox": [350, 200, 370, 280], "class_id": 1, "confidence": 0.9}]}
        self.runtime.store_preview("overlay", Preview(frame, b"overlay"))
        self.runtime.sensor("flight", {"heartbeat_at": received, "mode": "MANUAL", "armed": True})
        self.assertEqual(self.fetch("mode", "POST", {**self.command, "mode": "VIDEO_CAPTURE"})[0], 200)
        with urlopen(self.address + "/api/v1/video/overlay?id=17", timeout=2) as response:
            self.assertEqual(response.headers["X-Frame-Id"], "17")
            self.assertEqual(response.read(), b"overlay")

        _, state = self.fetch("status")
        self.assertEqual(state["operating_mode"], "VIDEO_CAPTURE")
        self.assertTrue(state["runtime"]["detection_enabled"])
        self.assertEqual(state["runtime"]["previews"]["overlay"]["detections"], frame["detections"])
        self.assertEqual(state["ai_flight_control"],
                         {"enabled": False, "reason": "VIDEO_CAPTURE_OUTPUT_BLOCKED"})
        self.assertEqual(state["flight"]["authority"], "READ_ONLY")
        self.assertFalse(state["spray"]["permitted"])
        self.assertEqual(state["simulation"]["state"], "STANDBY")
        self.assertIsNone(state["simulation"]["alignment"]["sample"])
        self.assertIsNone(self.controller.mission.owner)
        self.assertEqual(self.fetch("simulation/heartbeat", "POST", self.command), (200, {"ok": True}))
        for request in (self.command, {**self.command, "request_id": str(uuid4())}):
            self.assertEqual(self.fetch("mission/enable", "POST", request),
                             (409, {"error": "VIDEO_CAPTURE_OUTPUT_BLOCKED"}))
        self.assertEqual(self.fetch("mode", "POST", {**self.command, "mode": "LIVE"}),
                         (409, {"error": "LIVE_OUTPUT_DISABLED"}))
        self.dry_run()
        self.assertEqual(self.fetch("status")[1]["simulation"]["state"], "STANDBY")

    def test_preview_apply_conflict_and_separate_mount_confirmation(self):
        path = "calibration/nozzle/"
        example = {"session_id": self.controller.session_id, "version": 1, "profile_id": QUAD,
                   "offset_x": 40, "offset_y": 80, "spacing": 100}
        code, preview = self.fetch(path + "preview", "POST", example)
        self.assertEqual(code, 200)
        self.assertEqual(preview["active_reference"], [360, 320])
        self.assertEqual(preview["nozzles"], [[210, 320], [310, 320], [410, 320], [510, 320]])
        self.assertEqual(self.fetch("status")[1]["payload"]["selected_profile"], SINGLE)
        self.assertEqual(self.fetch(path + "apply", "POST", example)[0], 200)
        self.assertEqual(self.fetch(path + "apply", "POST", example), (409, {"error": "CONFIG_VERSION_MISMATCH"}))
        code, state = self.fetch("status")
        self.assertFalse(state["payload"]["mount_confirmed"])
        self.assertFalse(state["payload"]["calibration_verified"])
        self.assertIsNone(state["payload"]["saved"])
        self.assertEqual(state["simulation"]["alignment"]["aim"]["nozzles"], preview["nozzles"])
        self.assertFalse(state["spray"]["permitted"])
        for route in ("flight/command", "servo/command", "valve/open", "spray/enable"):
            self.assertEqual(self.fetch(route, "POST", self.command)[0], 404)

    def test_invalid_config_and_armed_configuration_guard(self):
        route = "calibration/nozzle/apply"
        data = {"session_id": self.controller.session_id, "version": 1, "profile_id": QUAD,
                "offset_x": 40, "offset_y": 80, "spacing": 100}
        for invalid in ({"offset_x": float("nan")}, {"offset_y": float("inf")}, {"spacing": -1},
                        {"spacing": 210}, {"offset_y": -300}, {"profile_id": "2x2"}):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.fetch(route, "POST", {**data, **invalid})[0], 400)
                self.assertEqual(self.fetch("status")[1]["payload"]["config_version"], 1)
        self.runtime.sensor("flight", {"heartbeat_at": monotonic(), "armed": True})
        self.assertEqual(self.fetch(route, "POST", data), (409, {"error": "FLIGHT_CONFIG_LOCKED"}))
        self.runtime.sensor("flight", {"heartbeat_at": monotonic(), "armed": False, "landed_state": 2})
        self.assertEqual(self.fetch(route, "POST", data), (409, {"error": "FLIGHT_CONFIG_LOCKED"}))
        self.runtime.sensor("flight", {"heartbeat_at": monotonic() - 5, "armed": False})
        self.assertEqual(self.fetch(route, "POST", data), (409, {"error": "FLIGHT_CONFIG_LOCKED"}))

    def test_current_alignment_edit_needs_explicit_save(self):
        with tempfile.TemporaryDirectory() as root:
            self.controller.payload.path = Path(root) / "settings.json"
            data = {"session_id": self.controller.session_id, "version": 1,
                    "config_version": 1, "enter_x": 95}
            self.assertEqual(self.fetch("config/alignment", "PATCH", data)[0], 200)
            self.assertFalse(self.controller.payload.path.exists())
            data = {"session_id": self.controller.session_id, "version": 2}
            self.assertEqual(self.fetch("calibration/nozzle/save", "POST", data)[0], 200)
            restored = Controller(self.runtime, self.controller.payload.path)
            self.assertEqual(restored.mission.profile.enter_x, 95)

    def test_mode_change_and_timeout_clear_mission(self):
        self.dry_run()
        self.fetch("simulation/fault", "POST", {**self.command, "fault": "MODE_TIMEOUT"})
        code, operation = self.fetch("mission/enable", "POST", self.command)
        self.assertEqual(code, 202)
        self.controller.advance(monotonic() + 2.1)
        state = self.fetch("status")[1]
        self.assertEqual(state["simulation"]["reason"], "MODE_TIMEOUT")
        self.assertEqual(state["simulation"]["operation"]["status"], "REJECTED")
        self.assertFalse(state["live_available"])
        self.assertEqual(self.fetch("mode", "POST", {**self.command, "mode": "DETECTION"})[0], 200)
        self.assertEqual(self.fetch("status")[1]["simulation"]["mode"], "MANUAL")


class PayloadTests(unittest.TestCase):
    def test_coordinates_and_spacing_changes(self):
        base = Calibration(40, 80, 100).aim(QUAD, 1)
        moved = Calibration(50, 90, 100).aim(QUAD, 2)
        self.assertEqual(moved["nozzles"], [(x + 10, y + 10) for x, y in base["nozzles"]])
        self.assertEqual(moved["total_spacing_px"], 300)
        expanded = Calibration(40, 80, 120).aim(QUAD, 2)
        self.assertEqual(expanded["active_reference"], base["active_reference"])
        self.assertEqual(expanded["nozzles"], [(180, 320), (300, 320), (420, 320), (540, 320)])
        self.assertEqual(expanded["total_spacing_px"], 360)
        self.assertEqual(Calibration(-15, -10).aim(SINGLE, 1)["nozzles"], [(305, 230)])
        self.assertEqual(Calibration().aim(SINGLE, 1)["nozzles"], [(320, 240)])

    def test_profiles_migrate_and_prepare_clean_restart(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "alignment.json"
            path.write_text('{"version": 4, "enter_x": 99}')
            runtime = Runtime("oak", Path("/unused"))
            controller = Controller(runtime, path)
            self.assertEqual(controller.mission.profile.enter_x, 99)
            controller.calibration("apply", {"version": 4, "profile_id": QUAD, "mount_confirmed": True,
                                            "offset_x": 40, "offset_y": 80, "spacing": 100}, monotonic())
            self.assertEqual(controller.mission.profile.enter_x, 100)
            self.assertTrue(controller.payload.confirmed)
            self.assertEqual(Controller(runtime, path).payload.selected, SINGLE)
            controller.calibration("save", {"version": 5}, monotonic())
            resumed = Controller(runtime, path)
            self.assertEqual(resumed.payload.selected, QUAD)
            self.assertEqual(resumed.payload.active[QUAD].offset_x, 40)
            self.assertEqual(resumed.payload.active[SINGLE].alignment.enter_x, 99)
            self.assertFalse(resumed.payload.confirmed)
            self.assertEqual(resumed.mode, "DETECTION")
            self.assertEqual(resumed.mission.state, "STANDBY")
            path.write_text("{invalid")
            recovered = Controller(runtime, path)
            self.assertEqual(recovered.payload.selected, SINGLE)
            self.assertFalse(recovered.payload.confirmed)

    def test_shape_and_target_lock(self):
        self.assertEqual(bbox_details((10, 10, 48, 20), 640, 480)["shape"], "HORIZONTAL")
        self.assertEqual(bbox_details((10, 10, 25, 48), 640, 480)["shape"], "VERTICAL")
        for bbox in ((10, 10, 18, 18), (10, 10, 180, 180)):
            self.assertEqual(bbox_details(bbox, 640, 480)["shape"], "COMPACT")
        self.assertEqual(bbox_details((0, 10, 15, 48), 640, 480)["shape"], "UNKNOWN")
        self.assertIsNone(bbox_details((0, 10, float("nan"), 48), 640, 480))
        track = DetectionTrack()
        frame = {"id": 1, "received": 3, "width": 640, "height": 480,
                 "detections": [{"bbox": [10, 10, 25, 48], "class_id": 1, "confidence": 0.9}]}
        first = track.observe(frame, 3.03)
        for _ in range(5):
            self.assertFalse(track.observe(frame, 3.03)["valid"])
        track.observe({**frame, "id": 2, "received": 3.1}, 3.13)
        third = track.observe({**frame, "id": 3, "received": 3.2}, 3.23)
        self.assertEqual(third["target_id"], first["target_id"])
        self.assertEqual(third["shape"], "VERTICAL")
        self.assertTrue(third["valid"])
        self.assertIsNone(track.observe(frame, 4.0))

    def test_rgb_error_matches_active_overlay_and_safety_status(self):
        runtime = Runtime("input.avi", Path("/unused"))
        controller = Controller(runtime)
        now = monotonic()
        controller.calibration("apply", {"version": 1, "profile_id": QUAD, "mount_confirmed": True,
                                        "offset_x": 40, "offset_y": 80, "spacing": 100}, now)
        controller.input_kind = "RGB"
        controller.mode = "DRY_RUN"
        advance(controller.mission, now + 0.01)
        for frame_id in range(1, 11):
            received = now + 0.8 + frame_id / 8
            frame = {"id": frame_id, "received": received, "width": 640, "height": 360,
                     "detections": [{"bbox": [350, 200, 370, 280], "class_id": 1, "confidence": 0.9}]}
            runtime.store_preview("overlay", Preview(frame, b""))
            controller.advance(received + 0.01)
        report = controller.alignment_snapshot(controller.mission.snapshot())
        self.assertEqual(report["target_center"], (360, 320))
        self.assertEqual((report["sample"]["x"], report["sample"]["y"]), (0, 0))
        self.assertEqual(report["individual_comparison"], [[150, 0], [50, 0], [-50, 0], [-150, 0]])
        self.assertTrue(report["ready"])
        self.assertIsNone(report["sample"]["distance_error"])
        self.assertFalse(controller.snapshot()["spray"]["permitted"])
        controller.advance(received + 0.5)
        self.assertFalse(controller.mission.alignment.aligned)
        self.assertEqual(controller.mission.alignment.reason, "TARGET_STALE")
        controller.mission.release(now)
        controller.calibration("apply", {"version": 2, "profile_id": SINGLE, "offset_x": 0,
                                        "offset_y": 0, "spacing": None}, now)
        self.assertIsNone(controller.mission.alignment.sample)

    def test_replay_comparison_uses_loaded_reference(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "trace.jsonl"
            records = []
            for i in range(10):
                records.append({"session_id": "test", "mission_id": "trial", "config_version": 1,
                                "evaluated": 1 + i / 10, "captured": 1 + i / 10, "frame_id": i,
                                "target_id": "target", "target_center": [460, 240], "distance_error": None})
            path.write_text("".join(json.dumps(row) + "\n" for row in records))
            outputs = compare_recording(path, Profile(), (460, 240))["recordings"][0]["results"]
            self.assertIsNone(outputs["relaxed_proposal"]["first_aligned_sec"])
            self.assertAlmostEqual(outputs["active_policy"]["first_aligned_sec"], 0.9)
