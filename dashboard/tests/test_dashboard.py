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
from runtime import Runtime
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

    def test_command_deduplication_and_no_live_authority(self):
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
        self.fetch("mission/enable", "POST", self.command)
        request = {**self.command, "request_id": str(uuid4())}
        self.assertEqual(self.fetch("detection/disable", "POST", request)[0], 200)
        _, state = self.fetch("status")
        self.assertEqual(state["simulation"]["state"], "STANDBY")
        self.assertEqual(state["simulation"]["reason"], "DETECTION_OFF")
        request["request_id"] = str(uuid4())
        self.assertEqual(self.fetch("mission/enable", "POST", request),
                         (409, {"error": "DETECTION_DISABLED"}))
