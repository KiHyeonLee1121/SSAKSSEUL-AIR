"""Single-owner OAK capture. Camera timestamps are preserved per stream."""
from hashlib import sha256
import json
import os
from pathlib import Path
from time import monotonic

import cv2
import numpy as np


def build_pipeline(dai, features, imu_type):
    sockets = dai.CameraBoardSocket
    if sockets.CAM_A not in features:
        raise RuntimeError("CAM_A 컬러 센서를 찾을 수 없습니다")
    pipeline = dai.Pipeline()
    streams = []

    def output(name, port):
        node = pipeline.create(dai.node.XLinkOut)
        node.setStreamName(name)
        node.input.setBlocking(False)
        node.input.setQueueSize(4)
        port.link(node.input)
        streams.append(name)

    rgb = pipeline.create(dai.node.ColorCamera)
    rgb.setBoardSocket(sockets.CAM_A)
    rgb.setResolution(dai.ColorCameraProperties.SensorResolution.THE_1080_P)
    rgb.setPreviewSize(640, 360)
    rgb.setInterleaved(False)
    rgb.setColorOrder(dai.ColorCameraProperties.ColorOrder.BGR)
    rgb.setFps(15)
    output("rgb", rgb.preview)
    if sockets.CAM_B in features and sockets.CAM_C in features:
        stereo = pipeline.create(dai.node.StereoDepth)
        stereo.setLeftRightCheck(True)
        for name, socket, port in (("left", sockets.CAM_B, stereo.left),
                                   ("right", sockets.CAM_C, stereo.right)):
            mono = pipeline.create(dai.node.MonoCamera)
            mono.setBoardSocket(socket)
            mono.setResolution(dai.MonoCameraProperties.SensorResolution.THE_400_P)
            mono.setFps(15)
            mono.out.link(port)
            output(name, mono.out)
        output("depth", stereo.depth)
    if imu_type and imu_type.upper() not in ("NONE", "UNKNOWN"):
        imu = pipeline.create(dai.node.IMU)
        imu.enableIMUSensor([dai.IMUSensor.ACCELEROMETER_RAW, dai.IMUSensor.GYROSCOPE_RAW], 100)
        imu.setBatchReportThreshold(5)
        imu.setMaxBatchReports(10)
        output("imu", imu.out)
    return pipeline, streams


def blocked_usb_device():
    for device in Path("/sys/bus/usb/devices").glob("*"):
        try:
            if (device / "idVendor").read_text().strip() != "03e7":
                continue
            bus = int((device / "busnum").read_text())
            number = int((device / "devnum").read_text())
            node = Path(f"/dev/bus/usb/{bus:03d}/{number:03d}")
            if node.exists() and not os.access(node, os.R_OK | os.W_OK):
                return str(node)
        except (OSError, ValueError):
            continue
    return None


def oak_capture(stop, publish, sensor):
    import depthai as dai

    found, info = dai.Device.getFirstAvailableDevice()
    if not found:
        blocked = blocked_usb_device()
        if blocked:
            raise RuntimeError(f"Movidius USB 장치는 열거됐으나 카메라 사용 권한이 없습니다 ({blocked})")
        raise RuntimeError("OAK 카메라가 감지되지 않았습니다")
    with dai.Device(info) as device:
        features = {item.socket: item for item in device.getConnectedCameraFeatures()}
        sockets = dai.CameraBoardSocket
        imu_type = device.getConnectedIMU()
        pipeline, streams = build_pipeline(dai, features, imu_type)
        try:
            calibration = json.dumps(device.readCalibration().eepromToJson(), sort_keys=True)
            calibration_id = sha256(calibration.encode()).hexdigest()
        except (RuntimeError, TypeError, ValueError):
            calibration_id = None
        sensor("camera", {
            "connected": True, "usb_speed": device.getUsbSpeed().name,
            "imu_model": imu_type or None,
            "sensors": {socket.name: feature.sensorName for socket, feature in features.items()},
            "rgb_autofocus": features[sockets.CAM_A].hasAutofocus,
            "depth_aligned_to_rgb": False, "calibration_id": calibration_id,
        })
        device.startPipeline(pipeline)
        queues = {name: device.getOutputQueue(name, maxSize=4, blocking=False) for name in streams}
        last_rgb = monotonic()
        while not stop.wait(0.004):
            for name, queue in queues.items():
                packets = queue.tryGetAll()
                if not packets:
                    continue
                packet = packets[-1]
                if name == "imu":
                    batch = [sample for item in packets for sample in item.packets]
                    if batch:
                        gyro = batch[-1].gyroscope
                        sensor("imu", {"timestamp_s": gyro.getTimestampDevice().total_seconds(),
                                       "clock": "oak_device", "batch_samples": len(batch),
                                       "gyro_rad_s": [gyro.x, gyro.y, gyro.z]})
                    continue
                metadata = {"sequence": packet.getSequenceNum(),
                            "timestamp_s": packet.getTimestampDevice().total_seconds(),
                            "clock": "oak_device", "calibration_id": calibration_id}
                if name == "rgb":
                    last_rgb = monotonic()
                    # DepthAI's host-synchronized timestamp shares the dai.Clock domain.
                    transit = (dai.Clock.now() - packet.getTimestamp()).total_seconds() * 1000
                    metadata["capture_to_host_ms"] = round(transit, 1) if transit >= 0 else None
                if name == "depth":
                    image = packet.getFrame()
                    valid = image > 0
                    metadata["valid_percent"] = round(float(valid.mean() * 100), 1)
                    preview = (np.clip(image, 0, 6000) / (6000 / 255)).astype(np.uint8)
                    frame = cv2.applyColorMap(preview, cv2.COLORMAP_TURBO)
                    frame[~valid] = 0
                else:
                    frame = packet.getCvFrame()
                if name == "left" or name == "right":
                    metadata["sensor_type"] = "mono"
                publish(name, frame, metadata)
            if monotonic() - last_rgb > 4:
                raise RuntimeError("OAK RGB 프레임 수신이 중단됐습니다")
