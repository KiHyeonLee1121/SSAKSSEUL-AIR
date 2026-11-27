import json
from statistics import median
import sys
from threading import Barrier, Thread
from time import monotonic, sleep
from urllib.request import urlopen

url = f"http://127.0.0.1:{int(sys.argv[1])}/api/v1/"
clients = int(sys.argv[2])
duration = float(sys.argv[3])
ready = Barrier(clients)
result = []
def client():
    received = missing = 0
    measurements = []
    frame_id = None
    ready.wait()
    until = monotonic() + duration
    while monotonic() < until:
        start = monotonic()
        with urlopen(url + "status", timeout=4) as response:
            status = json.load(response)
        runtime = status["runtime"]
        measurements.append([runtime["capture_fps"], runtime["inference_fps"], runtime["p95_ms"]])
        frame = runtime["previews"].get("overlay")
        if frame and frame["id"] != frame_id:
            frame_id = frame["id"]
            try:
                with urlopen(url + f"video/overlay?id={frame_id}", timeout=4) as response:
                    response.read()
                received += 1
            except OSError:
                missing += 1
        sleep(max(0, .65 - (monotonic() - start)))
    result.append((received, missing, measurements, runtime.get("performance"), runtime["sensors"].get("host")))
threads = [Thread(target=client) for _ in range(clients)]
for thread in threads: thread.start()
for thread in threads: thread.join()
assert len(result) == clients
measures = list(zip(*(r for client in result for r in client[2])))
medians = []
for measure in measures:
    samples = [value for value in measure if value is not None]
    medians.append(median(samples) if samples else None)
print(json.dumps({"clients": clients, "duration": duration,
                  "requests_served": sum(r[0] for r in result), "misses": sum(r[1] for r in result),
                  "median_capture_inference_p95": medians,
                  "performance_last": result[0][3], "host_last": result[0][4]}))
