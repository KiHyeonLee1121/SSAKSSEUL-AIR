"""Passive sensor readers. Neither reader sends data to a device."""
import socket
from time import monotonic


def mavlink_receiver(stop, publish, port, system_id):
    from pymavlink import mavutil
    from pymavlink.dialects.v20 import ardupilotmega as mav

    parser = mav.MAVLink(None)
    parser.robust_parsing = True
    last = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
        listener.bind(("127.0.0.1", port))
        listener.settimeout(0.25)
        while not stop.is_set():
            try:
                datagram = listener.recv(65535)
            except TimeoutError:
                continue
            for message in parser.parse_buffer(datagram) or ():
                if message.get_srcSystem() != system_id or message.get_srcComponent() != mav.MAV_COMP_ID_AUTOPILOT1:
                    continue
                kind = message.get_type()
                if kind == "HEARTBEAT" and message.autopilot != mav.MAV_AUTOPILOT_INVALID:
                    last.update(heartbeat_at=monotonic(), mode=mavutil.mode_string_v10(message),
                                family={mav.MAV_AUTOPILOT_PX4: "PX4",
                                        mav.MAV_AUTOPILOT_ARDUPILOTMEGA: "ArduPilot"}.get(message.autopilot),
                                armed=bool(message.base_mode & mav.MAV_MODE_FLAG_SAFETY_ARMED),
                                system_id=system_id)
                elif kind == "EXTENDED_SYS_STATE":
                    last.update(landed_state=message.landed_state, landed_at=monotonic())
                elif kind == "SYS_STATUS":
                    voltage = message.voltage_battery
                    last.update(battery_voltage_v=voltage / 1000 if 0 < voltage < 65535 else None,
                                battery_at=monotonic())
                elif kind == "AUTOPILOT_VERSION":
                    version = message.flight_sw_version
                    last["version"] = ".".join(str((version >> shift) & 255) for shift in (24, 16, 8))
                elif kind in ("ESTIMATOR_STATUS", "EKF_STATUS_REPORT"):
                    last.update(estimator_flags=message.flags, estimator_at=monotonic())
                else:
                    continue
                publish("flight", last)


class TFLunaDecoder:
    def __init__(self, require_checksum=False):
        self.require_checksum = require_checksum
        self.buffer = bytearray()

    def feed(self, data):
        self.buffer.extend(data)
        while self.buffer:
            start = self.buffer.find(b"\x59\x59")
            if start < 0:
                self.buffer[:] = self.buffer[-1:] if self.buffer[-1] == 0x59 else b""
                return
            del self.buffer[:start]
            if len(self.buffer) < 9:
                return
            packet = self.buffer[:9]
            if self.require_checksum and sum(packet[:8]) & 255 != packet[8]:
                del self.buffer[0]
                continue
            del self.buffer[:9]
            cm = int.from_bytes(packet[2:4], "little")
            strength = int.from_bytes(packet[4:6], "little")
            valid = 20 <= cm <= 800 and 100 <= strength < 65535
            yield {"valid": valid, "meters": cm / 100 if valid else None,
                   "signal": strength, "checksum_required": self.require_checksum}


def tfluna_receiver(stop, publish, path, baud, require_checksum):
    import serial

    while not stop.is_set():
        try:
            decoder = TFLunaDecoder(require_checksum)
            with serial.Serial(path, baudrate=baud, timeout=0.25, exclusive=True) as device:
                while not stop.is_set():
                    chunk = device.read(max(1, min(device.in_waiting, 4096)))
                    for sample in decoder.feed(chunk):
                        publish("range", sample)
        except (OSError, serial.SerialException) as exc:
            publish("range", {"valid": False, "meters": None, "error": str(exc)})
            stop.wait(3)
