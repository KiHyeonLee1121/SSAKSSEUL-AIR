"""Best-effort read-only Jetson and Linux metrics."""
from pathlib import Path
import subprocess


def read_text(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def read_int(path):
    try:
        return int(read_text(path))
    except (TypeError, ValueError):
        return None


def power_mode():
    try:
        result = subprocess.run(["nvpmodel", "-q"], capture_output=True, text=True, timeout=2, check=True)
        return result.stdout.splitlines()[0].removeprefix("NV Power Mode: ").strip()
    except (OSError, subprocess.SubprocessError, IndexError):
        return None


def monitor(stop, publish):
    previous_cpu = None
    mode = power_mode()
    zones = {zone: read_text(zone / "type") for zone in Path("/sys/class/thermal").glob("thermal_zone*")}
    gpu = next(Path("/sys/class/devfreq").glob("*.gpu"), None)
    while not stop.is_set():
        cpu = (read_text("/proc/stat") or "").splitlines()
        usage = None
        if cpu:
            ticks = [int(value) for value in cpu[0].split()[1:9]]
            idle, total = ticks[3] + ticks[4], sum(ticks)
            if previous_cpu and total > previous_cpu[1]:
                usage = round(100 * (1 - (idle - previous_cpu[0]) / (total - previous_cpu[1])), 1)
            previous_cpu = idle, total
        memory = {}
        for line in (read_text("/proc/meminfo") or "").splitlines():
            key, value = line.split(":", 1)
            if key in ("MemTotal", "MemAvailable"):
                memory[key] = int(value.split()[0])
        ram = round((memory["MemTotal"] - memory["MemAvailable"]) / 1024) if len(memory) == 2 else None
        gpu_load = read_int(gpu / "device/load") if gpu else None
        temperatures = {}
        for zone, name in zones.items():
            value = read_int(zone / "temp")
            if name and value is not None and 0 < value < 150_000:
                temperatures[name] = round(value / 1000, 1)
        publish("host", {"cpu_percent": usage, "ram_used_mib": ram,
                         "ram_total_mib": round(memory["MemTotal"] / 1024) if len(memory) == 2 else None,
                         "gpu_percent": round(gpu_load / 10, 1) if gpu_load is not None else None,
                         "temperatures_c": temperatures, "power_mode": mode,
                         "throttling": "NOT_VERIFIED"})
        stop.wait(2)
