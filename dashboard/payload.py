"""Pixel calibration and versioned settings for the isolated dashboard."""
from dataclasses import asdict, dataclass, field, replace
import json
from math import isfinite
import os
from tempfile import NamedTemporaryFile

from mission import OBSERVATION_MAX_AGE, Profile

WIDTH, HEIGHT = 640, 480
CENTER = (WIDTH / 2, HEIGHT / 2)
SINGLE = "single_nozzle"
QUAD = "quad_nozzle_linear"
PROFILES = (SINGLE, QUAD)


@dataclass(frozen=True)
class Calibration:
    offset_x: float = 0
    offset_y: float = 0
    spacing: float | None = None
    alignment: Profile = field(default_factory=Profile)

    @classmethod
    def default(cls, profile_id):
        # A visible preview seed for the isolated simulation.
        return cls(spacing=100 if profile_id == QUAD else None)

    def aim(self, profile_id, version):
        x, y = CENTER
        group = (x + self.offset_x, y + self.offset_y)
        points = [group]
        if profile_id == QUAD:
            points = [(group[0] + step * self.spacing, group[1])
                      for step in (-1.5, -0.5, 0.5, 1.5)]
        if not all(0 <= px < WIDTH and 0 <= py < HEIGHT for px, py in [group, *points]):
            raise ValueError("AIM_OUT_OF_FRAME")
        return {
            "profile_id": profile_id, "config_version": version,
            "image_size": [WIDTH, HEIGHT], "camera_reference": CENTER,
            "active_reference": group, "nozzles": points,
            "policy": "GROUP_CENTER" if profile_id == QUAD else "SINGLE_NOZZLE",
            "total_spacing_px": 3 * self.spacing if profile_id == QUAD else None,
        }

    @classmethod
    def parse(cls, profile_id, values, alignment):
        if set(values) != {"offset_x", "offset_y", "spacing"}:
            raise ValueError("CONFIG_FIELDS_INVALID")
        for name in ("offset_x", "offset_y"):
            if type(values[name]) not in (int, float) or not -WIDTH <= values[name] <= WIDTH:
                raise ValueError("OFFSET_INVALID")
        spacing = values["spacing"]
        if profile_id == QUAD:
            if type(spacing) not in (int, float) or not 0 < spacing < WIDTH / 3:
                raise ValueError("SPACING_INVALID")
        elif spacing is not None:
            raise ValueError("SPACING_NOT_APPLICABLE")
        result = cls(**values, alignment=alignment)
        result.aim(profile_id, 0)
        return result


def read_alignment(raw):
    changes = dict(raw)
    version = changes.pop("version")
    if type(version) is not int or version < 1:
        raise ValueError("CONFIG_VERSION_INVALID")
    return Profile(version=version - 1).update({**changes, "version": version - 1})


class PayloadSettings:
    def __init__(self, path, log):
        self.path = path
        self.log = log
        self.version = 1
        self.selected = SINGLE
        self.active = {key: Calibration.default(key) for key in PROFILES}
        self.saved = None
        self.confirmed = False
        if path is not None:
            self.load()

    def load(self):
        try:
            raw = json.loads(self.path.read_text())
            if "schema_version" not in raw:
                alignment = read_alignment(raw)
                profiles = {**self.active, SINGLE: replace(self.active[SINGLE], alignment=alignment)}
                selected, version = SINGLE, alignment.version
            else:
                if raw["schema_version"] != 2:
                    raise ValueError("CONFIG_SCHEMA_INVALID")
                version, selected = raw["config_version"], raw["selected_profile"]
                if type(version) is not int or version < 1 or selected not in PROFILES:
                    raise ValueError("CONFIG_HEADER_INVALID")
                profiles = {}
                for profile_id in PROFILES:
                    values = dict(raw["profiles"][profile_id])
                    alignment = read_alignment(values.pop("alignment"))
                    profiles[profile_id] = Calibration.parse(profile_id, values, alignment)
            self.active, self.selected, self.version = profiles, selected, version
            self.saved = self.document(profiles, selected, version)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            self.log("SIMULATION_PROFILE_LOAD_ERROR", reason=str(exc))

    @staticmethod
    def document(profiles, selected, version):
        return {"schema_version": 2, "config_version": version, "selected_profile": selected,
                "profiles": {key: asdict(value) for key, value in profiles.items()}}

    def check_version(self, version):
        if type(version) is not int or version != self.version:
            raise RuntimeError("CONFIG_VERSION_MISMATCH")

    def save(self, profiles=None, version=None):
        if self.path is None:
            raise RuntimeError("CONFIG_STORE_UNAVAILABLE")
        document = self.document(profiles if profiles is not None else self.active, self.selected,
                                 version if version is not None else self.version)
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False) as handle:
                temporary = self.path.parent / os.path.basename(handle.name)
                json.dump(document, handle, allow_nan=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(self.path)
        except OSError as exc:
            self.log("SIMULATION_PROFILE_WRITE_ERROR", reason=str(exc))
            raise RuntimeError("CONFIG_SAVE_FAILED") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self.saved = document

    def snapshot(self):
        current = self.active[self.selected]
        return {
            **self.document(self.active, self.selected, self.version),
            "saved": self.saved, "can_save": self.path is not None,
            "mount_confirmed": self.confirmed, "hardware_verified": False,
            "calibration_verified": False, "aim": current.aim(self.selected, self.version),
            "coordinate_space": "SIMULATED_FULL_RGB_640X480",
            "valve_design": "COMMON_VALVE_UNVERIFIED" if self.selected == QUAD else "UNKNOWN",
        }


def bbox_details(bbox, width, height):
    if not isinstance(bbox, (tuple, list)) or len(bbox) != 4 or not all(
            type(value) in (int, float) and isfinite(value) for value in bbox):
        return None
    left, top, right, bottom = bbox
    if not (0 <= left < right <= width and 0 <= top < bottom <= height):
        return None
    ratio = (right - left) / (bottom - top)
    clipped = left == 0 or top == 0 or right == width or bottom == height
    valid = not clipped and min(right - left, bottom - top) >= 3
    shape = "UNKNOWN"
    if valid:
        shape = "HORIZONTAL" if ratio >= 1.5 else "VERTICAL" if ratio <= 0.67 else "COMPACT"
    return {"center": ((left + right) * WIDTH / (2 * width), (top + bottom) * HEIGHT / (2 * height)),
            "shape": shape, "ratio": round(ratio, 3), "valid": valid}


def overlap(a, b):
    shared = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    area = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1])
    return shared / (area - shared)


class DetectionTrack:
    """Maintain a conservative frame-to-frame lock and stabilize the shape label."""
    def __init__(self):
        self.serial = 0
        self.reset()

    def reset(self):
        self.frame_id = None
        self.target_id = None
        self.previous = None
        self.current = None
        self.shape = "UNKNOWN"
        self.pending_shape = None
        self.pending_count = 0

    def observe(self, frame, now):
        if not frame or not 0 <= now - frame["received"] <= OBSERVATION_MAX_AGE:
            self.reset()
            return None
        if frame["id"] == self.frame_id:
            return self.current
        width, height = frame["width"], frame["height"]
        candidates = []
        for detection in frame["detections"]:
            details = bbox_details(detection["bbox"], width, height)
            if details is not None:
                candidates.append((detection, details))
        previous = self.previous
        matches = []
        if previous and now - previous["received"] <= OBSERVATION_MAX_AGE and previous["size"] == (width, height):
            matches = [(overlap(item[0]["bbox"], previous["bbox"]), item) for item in candidates
                       if item[0]["class_id"] == previous["class_id"]]
            matches = sorted((pair for pair in matches if pair[0] >= 0.3), key=lambda pair: pair[0], reverse=True)
        if not candidates:
            self.reset()
            self.frame_id = frame["id"]
            return None
        if matches and (len(matches) == 1 or matches[0][0] - matches[1][0] >= 0.1):
            detection, details = matches[0][1]
        else:
            self.reset()
            self.serial += 1
            self.target_id = f"rgb-{self.serial}"
            detection, details = max(candidates, key=lambda item: item[0]["confidence"])
        self.frame_id = frame["id"]
        self.previous = {**detection, "size": (width, height), "received": frame["received"]}
        candidate = details["shape"]
        if candidate == self.pending_shape:
            self.pending_count += 1
        else:
            self.pending_shape, self.pending_count = candidate, 1
        if candidate == "UNKNOWN" or self.pending_count >= 3:
            self.shape = candidate
        self.current = {**details, "shape": self.shape,
                        "valid": details["valid"] and self.shape == candidate and self.pending_count >= 3,
                        "target_id": self.target_id, "frame_id": frame["id"], "captured": frame["received"],
                        "bbox": detection["bbox"], "image_size": (width, height),
                        "calibration_id": frame.get("calibration_id")}
        return self.current
