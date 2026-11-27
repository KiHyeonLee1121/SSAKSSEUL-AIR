"""Export and compare observations without starting the dashboard or any sensor transport."""
import json
import logging
from logging.handlers import RotatingFileHandler
from math import isfinite
import os

from mission import Sample, compare

MAX_LOG_SIZE = 2_000_000


class ObservationFile(RotatingFileHandler):
    def _open(self):
        fd = os.open(self.baseFilename, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        return os.fdopen(fd, "a", encoding="utf-8")


def open_recorder(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = ObservationFile(path, maxBytes=MAX_LOG_SIZE, backupCount=2, encoding="utf-8")
    logger = logging.Logger("observations")
    logger.addHandler(handler)
    return logger, handler


def compare_recording(path, profile=None, reference=(320, 240)):
    if path.stat().st_size > MAX_LOG_SIZE:
        raise ValueError("observation file is larger than one recording segment")
    groups = {}
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            raw = json.loads(line)
            key = (raw["session_id"], raw["mission_id"], raw["config_version"])
            stamp, captured = raw["evaluated"], raw["captured"]
            x, y = raw["target_center"]
            distance = raw["distance_error"]
            numbers = [stamp, captured, x, y] if distance is None else [stamp, captured, x, y, distance]
            if not all(type(value) in (int, float) and isfinite(value) for value in numbers):
                raise ValueError("invalid observation coordinates or timing")
            if type(raw["frame_id"]) is not int or not isinstance(raw["target_id"], str):
                raise ValueError("invalid observation identity")
            samples = groups.setdefault(key, [])
            if samples and stamp < samples[-1][0]:
                raise ValueError("observations must be recorded in time order")
            samples.append((stamp, Sample(raw["frame_id"], captured, raw["target_id"], x, y, distance)))
    if not groups:
        raise ValueError("no observations found")
    results = []
    for (session, mission, version), samples in groups.items():
        start = samples[0][0]
        results.append({
            "session_id": session, "mission_id": mission, "recorded_config_version": version,
            **compare([(stamp - start, Sample(sample.frame_id, sample.captured - start, sample.target_id,
                                              sample.x, sample.y, sample.distance_error))
                       for stamp, sample in samples], profile, reference),
        })
    return {"simulated": True, "recordings": results}
