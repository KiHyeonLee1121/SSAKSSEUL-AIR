"""Bounded frame exchange and one GPU worker for file and OAK inputs."""
import logging
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from threading import Condition, Event, Thread
from time import monotonic

import cv2
import numpy as np

from camera import oak_capture
from diagnostics import monitor as host_monitor


@dataclass
class Preview:
    metadata: dict
    jpeg: bytes


def mask_centers(masks):
    """Return the pixel-area center of each mask in the original frame."""
    if masks is None:
        return []

    from ultralytics.utils.ops import letterbox_span

    height, width = masks.orig_shape
    top, left, content_height, content_width = letterbox_span(masks.shape[1:], masks.orig_shape)
    centers = []
    for (x1, y1, x2, y2), mask in masks.numpy().crops():
        x, y = max(x1, left), max(y1, top)
        right = min(x2, left + content_width)
        bottom = min(y2, top + content_height)
        if x >= right or y >= bottom:
            centers.append(None)
            continue
        pixels = mask[y - y1:bottom - y1, x - x1:right - x1]
        moments = cv2.moments(pixels.astype(np.uint8, copy=False), binaryImage=True)
        area = moments["m00"]
        if not area:
            centers.append(None)
            continue
        centers.append([
            round((x - left + moments["m10"] / area + 0.5) * width / content_width, 1),
            round((y - top + moments["m01"] / area + 0.5) * height / content_height, 1),
        ])
    return centers


class Runtime:
    def __init__(self, source, checkpoint):
        self.source = source
        self.checkpoint = checkpoint
        self.cond = Condition()
        self.stop_event = Event()
        self.events = deque(maxlen=80)
        self.preview = {}
        self.preview_history = {}
        self.sensors = {}
        self.frame_id = 0
        self.latest = None
        self.capture_times = deque(maxlen=60)
        self.inference_times = deque(maxlen=60)
        self.detected_times = deque(maxlen=60)
        self.delivery_times = {name: deque(maxlen=120) for name in ("rgb", "overlay", "left", "right", "depth")}
        self.frame_latency = deque(maxlen=60)
        self.delivery_latency = deque(maxlen=120)
        self.ingest_latency = deque(maxlen=60)
        self.rgb_received = 0
        self.rgb_accepted = 0
        self.rgb_overwritten = 0
        self.capture_discontinuities = 0
        self.last_sensor_sequence = None
        self.last_inference_rgb_index = None
        self.capture_retries = 0
        self.input_state = "CONNECTING"
        self.input_error = None
        self.model_state = "LOADING"
        self.model_error = None
        self.detection = True
        self.generation = 0
        self.device = None
        self.classes = None
        self.warmup_ms = None

    def log(self, event, **details):
        with self.cond:
            self.events.append({"time": monotonic(), "event": event, **details})
        logging.info("%s %s", event, details)

    def start(self, readers=()):
        self.workers = [
            Thread(target=self.capture, name="capture", daemon=True),
            Thread(target=self.infer, name="cuda", daemon=True),
            Thread(target=self.monitor, name="host", args=("host", host_monitor, ()), daemon=True),
        ]
        for name, reader, args in readers:
            self.workers.append(Thread(target=self.monitor, name=name,
                                       args=(name, reader, args), daemon=True))
        for worker in self.workers:
            worker.start()

    def monitor(self, name, reader, args):
        try:
            reader(self.stop_event, self.sensor, *args)
        except Exception as exc:
            self.sensor(name, {"error": str(exc)})
            self.log("SENSOR_READER_ERROR", reader=name, reason=str(exc))

    def close(self):
        self.stop_event.set()
        with self.cond:
            self.cond.notify_all()
        for worker in self.workers:
            worker.join(timeout=3)

    def set_detection(self, enabled):
        with self.cond:
            if enabled != self.detection:
                self.generation += 1
                self.last_inference_rgb_index = None
                self.detection = enabled
                self.clear_overlay()
                self.cond.notify_all()
                self.log("DETECTION_ON" if enabled else "DETECTION_OFF")

    def clear_overlay(self):
        self.preview.pop("overlay", None)
        self.preview_history.pop("overlay", None)

    def store_preview(self, name, preview):
        self.preview[name] = preview
        self.preview_history.setdefault(name, deque(maxlen=8)).append(preview)

    @staticmethod
    def jpeg(frame):
        ok, data = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 78])
        if not ok:
            raise RuntimeError("JPEG 인코딩 실패")
        return data.tobytes()

    def publish(self, name, frame, metadata):
        received = monotonic()
        jpeg = self.jpeg(frame)
        metadata = {**metadata, "received": received,
                    "width": frame.shape[1], "height": frame.shape[0]}
        if name == "rgb":
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            metadata["sharpness"] = round(float(cv2.Laplacian(gray, cv2.CV_64F).var()), 1)
        with self.cond:
            self.frame_id += 1
            metadata["id"] = self.frame_id
            self.store_preview(name, Preview(metadata, jpeg))
            if name == "rgb":
                self.rgb_received += 1
                metadata["rgb_index"] = self.rgb_received
                sequence = metadata.get("sequence")
                if self.last_sensor_sequence is not None and type(sequence) is int:
                    self.capture_discontinuities += max(0, sequence - self.last_sensor_sequence - 1)
                self.last_sensor_sequence = sequence
                if metadata.get("capture_to_host_ms") is not None:
                    self.ingest_latency.append(metadata["capture_to_host_ms"])
                if self.input_state != "READY":
                    self.log("INPUT_READY")
                self.input_state, self.input_error = "READY", None
                self.latest = (metadata, frame)
                self.capture_times.append(received)
                self.cond.notify_all()

    def sensor(self, name, data):
        with self.cond:
            self.sensors[name] = {**data, "received": monotonic()}

    def sensor_status(self, name):
        with self.cond:
            return dict(self.sensors.get(name, {}))

    def capture_file(self):
        path = Path(self.source)
        if path.suffix.lower() in {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff"}:
            image = cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                raise ValueError("이미지 파일을 읽을 수 없습니다")
            self.publish("rgb", image, {"sequence": 1, "timestamp_s": 0, "clock": "media"})
            self.stop_event.wait()
            return
        capture = cv2.VideoCapture(str(path))
        try:
            if not capture.isOpened():
                raise ValueError("영상 파일을 읽을 수 없습니다")
            fps = capture.get(cv2.CAP_PROP_FPS)
            if not np.isfinite(fps) or not 1 <= fps <= 120:
                fps = 15.0
            sequence = 0
            while not self.stop_event.is_set():
                tick = monotonic()
                ok, frame = capture.read()
                if not ok:
                    if sequence == 0 or not capture.set(cv2.CAP_PROP_POS_FRAMES, 0):
                        raise ValueError("영상 프레임을 읽을 수 없습니다")
                    ok, frame = capture.read()
                    if not ok:
                        raise ValueError("영상 재생을 다시 시작할 수 없습니다")
                sequence += 1
                self.publish("rgb", frame, {"sequence": sequence, "clock": "media",
                                           "timestamp_s": capture.get(cv2.CAP_PROP_POS_MSEC) / 1000})
                self.stop_event.wait(max(0, 1 / fps - (monotonic() - tick)))
        finally:
            capture.release()

    def capture(self):
        while not self.stop_event.is_set():
            try:
                if self.source == "oak":
                    oak_capture(self.stop_event, self.publish, self.sensor)
                else:
                    self.capture_file()
                return
            except Exception as exc:
                with self.cond:
                    if self.input_error != str(exc):
                        self.log("INPUT_UNAVAILABLE", reason=str(exc))
                    self.input_state, self.input_error = "UNAVAILABLE", str(exc)
                    self.latest = None
                    self.generation += 1
                    self.capture_times.clear()
                    self.last_sensor_sequence = self.last_inference_rgb_index = None
                    self.capture_retries += 1
                    self.sensors.pop("camera", None)
                    self.sensors.pop("imu", None)
                    self.preview.clear()
                    self.preview_history.clear()
                    self.cond.notify_all()
                if self.source != "oak" or self.stop_event.wait(3):
                    return

    def infer(self):
        started = monotonic()
        try:
            import torch
            from ultralytics import YOLO

            if not torch.cuda.is_available():
                raise RuntimeError("PyTorch CUDA GPU가 인식되지 않습니다")
            model = YOLO(str(self.checkpoint))
            if model.task != "segment":
                raise RuntimeError("세그멘테이션 체크포인트가 필요합니다")
            model.predict(np.zeros((480, 640, 3), dtype=np.uint8),
                          device=0, imgsz=640, verbose=False)
            with self.cond:
                self.device = torch.cuda.get_device_name(0)
                self.classes = model.names
                self.warmup_ms = round((monotonic() - started) * 1000, 1)
                self.model_state = "READY"
                self.log("MODEL_READY", device=self.device, startup_ms=self.warmup_ms)
        except Exception as exc:
            with self.cond:
                self.model_state, self.model_error = "FAULT", str(exc)
                self.log("MODEL_FAULT", reason=str(exc))
            return

        processed = None
        while not self.stop_event.is_set():
            with self.cond:
                self.cond.wait_for(lambda: self.stop_event.is_set() or (
                    self.detection and self.latest is not None and
                    (self.generation, self.latest[0]["id"]) != processed))
                if self.stop_event.is_set():
                    return
                frame, image = self.latest
                generation = self.generation
                processed = (generation, frame["id"])
                index = frame["rgb_index"]
                if self.last_inference_rgb_index is not None:
                    self.rgb_overwritten += max(0, index - self.last_inference_rgb_index - 1)
                self.last_inference_rgb_index = index
                self.rgb_accepted += 1
            try:
                start = monotonic()
                result = model.predict(image, device=0, imgsz=640, verbose=False)[0]
                end = monotonic()
                detections = [
                    {"name": result.names[int(cls)], "class_id": int(cls),
                     "confidence": round(confidence, 4),
                     "bbox": [round(value, 1) for value in bbox]}
                    for cls, confidence, bbox in zip(
                        result.boxes.cls.tolist(), result.boxes.conf.tolist(), result.boxes.xyxy.tolist()
                    )
                ]
                for detection, center in zip(detections, mask_centers(result.masks)):
                    if center is not None:
                        detection["mask_center"] = center
                metadata = {
                    **frame, "inference_ms": round(result.speed["inference"], 1),
                    "processing_ms": round((end - start) * 1000, 1),
                    "frame_to_result_ms": round((end - frame["received"]) * 1000, 1),
                    "detections": detections, "mask_count": len(result.masks) if result.masks is not None else 0,
                }
                jpeg = self.jpeg(result.plot())
                with self.cond:
                    if self.detection and generation == self.generation and self.latest is not None:
                        if self.source == "oak" and monotonic() - frame["received"] > 1.5:
                            continue
                        self.store_preview("overlay", Preview(metadata, jpeg))
                        self.inference_times.append((end, metadata["inference_ms"]))
                        self.frame_latency.append(metadata["frame_to_result_ms"])
                        if detections:
                            self.detected_times.append(end)
                        self.model_error = None
            except Exception as exc:
                with self.cond:
                    if generation == self.generation:
                        self.clear_overlay()
                        if self.model_error != str(exc):
                            self.log("INFERENCE_ERROR", reason=str(exc))
                        self.model_error = str(exc)

    def preview_for(self, name, now, frame_id=None):
        with self.cond:
            if frame_id is None:
                preview = self.preview.get(name)
            else:
                preview = next((item for item in self.preview_history.get(name, ())
                                if item.metadata["id"] == frame_id), None)
            if preview and self.source == "oak" and now - preview.metadata["received"] > 1.5:
                return None
            return preview

    def delivered(self, name, metadata, now):
        with self.cond:
            window = self.delivery_times[name]
            window.append((now, metadata["id"]))
            self.delivery_latency.append((now - metadata["received"]) * 1000)

    @staticmethod
    def summary(values):
        values = sorted(values)
        if not values:
            return None
        return {"p50": round(values[(len(values) - 1) // 2], 1),
                "p95": round(values[(len(values) * 95 + 99) // 100 - 1], 1),
                "max": round(values[-1], 1)}

    @staticmethod
    def fps(times, now):
        recent = [stamp for stamp in times if now - stamp <= 4]
        if len(recent) < 2:
            return None
        return round((len(recent) - 1) / max(recent[-1] - recent[0], 1e-6), 1)

    def snapshot(self, now):
        with self.cond:
            previews = {}
            for name in self.preview:
                preview = self.preview_for(name, now)
                if preview:
                    previews[name] = {**preview.metadata, "age_ms": round((now - preview.metadata["received"]) * 1000)}
            inference = self.summary(latency for _, latency in self.inference_times)
            deliveries = {}
            for name, window in self.delivery_times.items():
                recent = {}
                for timestamp, frame_id in window:
                    if now - timestamp <= 4:
                        recent.setdefault(frame_id, timestamp)
                deliveries[name] = self.fps(recent.values(), now)
            recent_rgb = "rgb" in previews
            sensors = {name: data for name, data in self.sensors.items()
                       if recent_rgb or name not in ("camera", "imu")}
            if "imu" in sensors and now - sensors["imu"]["received"] > 1.5:
                sensors.pop("imu")
            return {
                "source": "OAK" if self.source == "oak" else "FILE_REPLAY",
                "source_name": "OAK-D" if self.source == "oak" else Path(self.source).name,
                "input": self.input_state if recent_rgb or self.input_state != "READY" else "STALE",
                "input_error": self.input_error, "model": self.model_state,
                "model_error": self.model_error, "model_classes": self.classes,
                "model_startup_ms": self.warmup_ms, "device": self.device,
                "detection_enabled": self.detection,
                "previews": previews, "sensors": sensors, "events": list(self.events),
                "capture_fps": self.fps(self.capture_times, now),
                "inference_fps": self.fps((stamp for stamp, _ in self.inference_times), now),
                "p95_ms": inference["p95"] if inference else None,
                "performance": {
                    "detections_fps": self.fps(self.detected_times, now),
                    "served_fps": deliveries, "capture_to_host_ms": self.summary(self.ingest_latency),
                    "inference_ms": inference, "host_to_result_ms": self.summary(self.frame_latency),
                    "host_to_http_ms": self.summary(self.delivery_latency), "queue_capacity": 1,
                    "queue_pending": int(self.detection and self.latest is not None and
                                         self.latest[0]["rgb_index"] != self.last_inference_rgb_index),
                    "rgb_received": self.rgb_received, "rgb_accepted": self.rgb_accepted,
                    "inference_overwritten": self.rgb_overwritten, "camera_sequence_gaps": self.capture_discontinuities,
                    "capture_retries": self.capture_retries,
                },
            }
