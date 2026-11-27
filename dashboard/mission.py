"""In-memory mission and alignment simulation. It has no hardware transport."""
from collections import deque
from dataclasses import asdict, dataclass, replace
from math import ceil, isfinite

OBSERVATION_MAX_AGE = 0.45


@dataclass(frozen=True)
class Profile:
    version: int = 1
    enter_x: int = 100
    enter_y: int = 80
    exit_x: int = 150
    exit_y: int = 130
    method: str = "rolling_majority"
    hold_sec: float = 0.3

    def update(self, values):
        values = dict(values)
        version = values.pop("version", None)
        if type(version) is not int or version != self.version:
            raise RuntimeError("CONFIG_VERSION_MISMATCH")
        fields = set(asdict(self)) - {"version"}
        if not values or values.keys() - fields:
            raise ValueError("CONFIG_FIELDS_INVALID")
        updated = {**asdict(self), **values, "version": self.version + 1}
        for field in ("enter_x", "exit_x", "enter_y", "exit_y"):
            value = updated[field]
            limit = 320 if field.endswith("_x") else 240
            if type(value) is not int or not 1 <= value <= limit:
                raise ValueError("CONFIG_PIXEL_RANGE")
        if updated["exit_x"] <= updated["enter_x"] or updated["exit_y"] <= updated["enter_y"]:
            raise ValueError("CONFIG_EXIT_MUST_EXCEED_ENTER")
        if updated["method"] not in ("rolling_majority", "continuous_duration"):
            raise ValueError("CONFIG_METHOD_INVALID")
        hold = updated["hold_sec"]
        if type(hold) not in (float, int) or not 0.1 <= hold <= 3:
            raise ValueError("CONFIG_DURATION_RANGE")
        return Profile(**updated)


@dataclass(frozen=True)
class Sample:
    frame_id: int
    captured: float
    target_id: str
    x: float
    y: float
    distance_error: float | None


class Alignment:
    def __init__(self, profile):
        self.profile = profile
        self.last_frame = -1
        self.reset()

    def reset(self):
        self.history = deque(maxlen=10)
        self.since = None
        self.last_at = None
        self.target = None
        self.sample = None
        self.decided = None
        self.aligned = False
        self.reason = "NO_OBSERVATION"

    def expired(self, now):
        return self.last_at is not None and now - self.last_at > OBSERVATION_MAX_AGE

    def observe(self, sample, now):
        if self.expired(now):
            self.reset()
            self.reason = "TARGET_STALE"
        if sample.frame_id <= self.last_frame:
            return self.aligned
        self.last_frame = sample.frame_id
        age = now - sample.captured
        if not all(map(isfinite, (age, sample.x, sample.y))) or not 0 <= age <= OBSERVATION_MAX_AGE:
            self.reset()
            self.reason = "TARGET_STALE"
            return False
        if sample.target_id != self.target:
            self.reset()
            self.target = sample.target_id
        self.last_at = sample.captured
        self.sample = sample
        self.decided = now
        p = self.profile
        if sample.distance_error is not None and (not isfinite(sample.distance_error) or abs(sample.distance_error) > 0.3):
            self.history.clear()
            self.since = None
            self.aligned = False
            self.reason = "DISTANCE_OUTSIDE_TOLERANCE"
            return False
        enter = abs(sample.x) <= p.enter_x and abs(sample.y) <= p.enter_y
        within_exit = abs(sample.x) <= p.exit_x and abs(sample.y) <= p.exit_y
        if self.aligned:
            if within_exit:
                return True
            self.history.clear()
            self.since = None
            self.aligned = False
        self.history.append(enter)
        if self.since is None and enter:
            self.since = sample.captured
        if not enter:
            self.since = None
        if p.method == "rolling_majority":
            self.aligned = len(self.history) == 10 and sum(self.history) >= ceil(10 * 0.7)
        else:
            self.aligned = self.since is not None and sample.captured - self.since >= p.hold_sec
        self.reason = "ALIGNED" if self.aligned else "COLLECTING"
        return self.aligned

    def snapshot(self):
        return {
            "ready": self.aligned,
            "reason": self.reason,
            "sample_count": len(self.history),
            "profile_version": self.profile.version,
            "sample": asdict(self.sample) if self.sample is not None else None,
            "host_to_decision_ms": round((self.decided - self.sample.captured) * 1000, 1)
            if self.sample is not None else None,
        }


# This fixture exercises the two policies on the same synthetic observation stream.
OFFSETS = [(180, 95), (118, 76), (90, 61), (79, 55), (68, 43), (105, 55),
           (61, 40), (52, 38), (45, 30), (101, 52), (42, 28), (40, 35),
           (38, 31), (50, 33), (42, 31), (22, 18), (21, 17), (19, 15),
           (20, 14), (21, 15), (20, 13), (20, 12)]


def fixture(index, now):
    x, y = OFFSETS[min(index, len(OFFSETS) - 1)]
    return Sample(index + 1, now, "simulated-01", x, y, 0.1)


def compare(samples=None, profile=None, reference=(320, 240)):
    fixture_input = samples is None
    if fixture_input:
        samples = [(i / 10, fixture(i, i / 10)) for i in range(len(OFFSETS))]
        samples = [(elapsed, replace(sample, x=sample.x + 320, y=sample.y + 240))
                   for elapsed, sample in samples]
    comparison = {}
    profiles = {
        "strict_example": Profile(enter_x=30, enter_y=25, exit_x=45, exit_y=40,
                                  method="continuous_duration", hold_sec=0.5),
        "relaxed_proposal": Profile(),
        "active_policy": profile or Profile(),
    }
    for name, profile in profiles.items():
        evaluation = Alignment(profile)
        first_ready = None
        entries = exits = valid_frames = 0
        previous = False
        aim = reference if name == "active_policy" else (320, 240)
        for elapsed, sample in samples:
            previous_frame = evaluation.last_frame
            aligned = evaluation.observe(replace(sample, x=sample.x - aim[0], y=sample.y - aim[1]), elapsed)
            if evaluation.last_frame != previous_frame and evaluation.sample is not None:
                valid_frames += 1
            entries += int(aligned and not previous)
            exits += int(previous and not aligned)
            if aligned and first_ready is None:
                first_ready = round(elapsed, 3)
            previous = aligned
        comparison[name] = {"first_aligned_sec": first_ready, "transitions": entries + exits,
                            "entries": entries, "exits": exits, "valid_frames": valid_frames}
    return {"source": "synthetic_fixture" if fixture_input else "recorded_observations",
            "samples": len(samples), "results": comparison}


class Mission:
    lease_sec = 8.0

    def __init__(self, profile=None, observer=None):
        self.observer = observer
        self.profile = profile or Profile()
        self.alignment = Alignment(self.profile)
        self.state = "STANDBY"
        self.reason = "WAITING_FOR_REQUEST"
        self.owner = None
        self.operation = None
        self.lease_until = 0.0
        self.mode = "MANUAL"
        self.fault = None
        self.phase_at = 0.0
        self.sample_index = 0
        self.sample_at = 0.0

    def transition(self, state, reason, now):
        self.state, self.reason, self.phase_at = state, reason, now

    def request(self, owner, operation, now):
        if self.owner is not None:
            raise RuntimeError("MISSION_ALREADY_REQUESTED")
        self.alignment = Alignment(self.profile)
        self.owner, self.operation = owner, operation
        self.lease_until = now + self.lease_sec
        self.operation.update(status="PENDING", reason="CHECKING")
        self.transition("REQUESTED", "CHECKING", now)

    def release(self, now, reason="OPERATOR_OFF", fault=False):
        if self.operation and self.operation["status"] == "PENDING":
            self.operation.update(status="REJECTED", reason=reason)
        self.owner = None
        self.mode = "MANUAL"
        self.alignment.reset()
        self.transition("FAULT" if fault else "STANDBY", reason, now)

    def heartbeat(self, owner, now):
        if self.owner == owner:
            if now >= self.lease_until:
                self.release(now, "SESSION_EXPIRED", fault=True)
            else:
                self.lease_until = now + self.lease_sec

    def tick(self, now):
        if self.owner is None:
            return
        if now >= self.lease_until:
            self.release(now, "SESSION_EXPIRED", fault=True)
        elif self.fault and self.fault not in ("MODE_REJECTED", "MODE_TIMEOUT"):
            self.release(now, self.fault, fault=True)
        elif self.state == "REQUESTED":
            self.transition("MODE_PENDING", "WAITING_FOR_SIMULATED_MODE", now)
        elif self.state == "MODE_PENDING" and self.fault == "MODE_TIMEOUT":
            if now - self.phase_at >= 2:
                self.release(now, "MODE_TIMEOUT", fault=True)
        elif self.state == "MODE_PENDING" and now - self.phase_at >= 0.65:
            if self.fault == "MODE_REJECTED":
                self.release(now, "MODE_REJECTED", fault=True)
                return
            self.mode = "SIMULATED_EXTERNAL"
            self.operation.update(status="APPROVED", reason="SIMULATED_MODE_CONFIRMED")
            self.sample_index = 0
            self.sample_at = now
            self.transition("TRACK_ALIGN", "SIMULATED_MODE_CONFIRMED", now)
        elif self.state in ("TRACK_ALIGN", "ALIGNMENT_READY") and now >= self.sample_at:
            sample = self.observer(self.sample_index, now) if self.observer else fixture(self.sample_index, now)
            if sample is not None:
                self.alignment.observe(sample, now)
            elif self.alignment.expired(now):
                self.alignment.reset()
                self.alignment.reason = "TARGET_STALE"
            aligned = self.alignment.aligned
            self.sample_index += 1
            self.sample_at = now + 0.1
            state = "ALIGNMENT_READY" if aligned else "TRACK_ALIGN"
            self.transition(state, self.alignment.reason, now)

    def configure(self, data, save=None):
        if self.owner is not None:
            raise RuntimeError("MISSION_ACTIVE")
        updated = self.profile.update(data)
        if save is not None:
            save(updated)
        self.profile = updated
        self.alignment = Alignment(self.profile)
        return asdict(self.profile)

    def snapshot(self):
        return {
            "mode": self.mode, "state": self.state, "reason": self.reason,
            "fault": self.fault, "alignment": self.alignment.snapshot(),
            "operation": {key: value for key, value in self.operation.items()
                          if key != "client_id"} if self.operation else None,
        }
