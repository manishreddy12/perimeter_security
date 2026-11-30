"""Webots Edge-1 controller: capture frames, run YOLO, and transmit result metadata."""

import json  # Creates compact application payloads before simulated LoRaWAN transport.
import sys  # Lets this nested Webots controller import project modules.
from pathlib import Path
from queue import Empty, Queue

# Webots Robot supplies simulated camera, keyboard, position, and radio devices.
from controller import Robot

# Webots starts a controller in its own folder, so add the repository root to module search paths.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import cv2
import numpy as np
import requests

from config import CAMERA_LORAWAN_DEVICE, CLOUD_URL, JETSON_NANO_PROFILE, MQTT_HOST, MQTT_PORT
from edge.app import EdgeService
from gateway.radio import UplinkEncoder


def main() -> None:
    """Capture Edge-1 frames, infer locally, and radio-uplink compact results."""
    robot = Robot()
    timestep = int(robot.getBasicTimeStep())

    # Names match the Camera, GPS, Keyboard, and Emitter nodes in the Edge-1 world file.
    camera = robot.getDevice("camera")
    camera.enable(timestep)
    position = robot.getDevice("position")
    position.enable(timestep)
    keyboard = robot.getKeyboard()
    keyboard.enable(timestep)
    emitter = robot.getDevice("uplink")

    # EdgeService puts completed inference envelopes here; this controller controls radio transmission.
    outgoing: Queue[dict] = Queue()
    encoder = UplinkEncoder()
    service = EdgeService(
        MQTT_HOST,
        MQTT_PORT,
        "webots-edge-1-jetson-nano",
        publish_result=outgoing.put,
        device_profile=JETSON_NANO_PROFILE,
    )
    service.client.loop_start()
    capture_pressed = False  # Detect one key press rather than repeatedly firing while C is held.
    initial_capture = True  # Sends one frame automatically after startup to prove the path.

    try:
        while robot.step(timestep) != -1:
            pressed = keyboard.getKey() == ord("C")
            if (initial_capture or (pressed and not capture_pressed)) and service.connected.is_set():
                initial_capture = False
                # Webots camera data is BGRA; YOLO/OpenCV consume the converted BGR image.
                frame = np.frombuffer(camera.getImage(), dtype=np.uint8)
                frame = frame.reshape(camera.getHeight(), camera.getWidth(), 4)
                image = cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
                success, jpeg = cv2.imencode(".jpg", image)
                # JPEG uses local HTTP because LoRaWAN carries only compact result metadata.
                if success:
                    try:
                        response = requests.post(
                            f"{CLOUD_URL}/api/webots/capture",
                            files={"image": ("webots-camera.jpg", jpeg.tobytes(), "image/jpeg")},
                            timeout=5,
                        )
                        response.raise_for_status()
                        event = response.json()
                        event["sensor_readings"] = {
                            "position_m": position.getValues(),
                            "edge_device": JETSON_NANO_PROFILE["device"],
                            "simulated_power_mode_w": JETSON_NANO_PROFILE["power_mode_w"],
                            "simulated_memory_mb": JETSON_NANO_PROFILE["memory_mb"],
                        }
                        # YOLO11n runs before the encrypted/fragmented result reaches the radio gateway.
                        service.report_result(event, service.model.predict_frame(image))
                    except requests.RequestException as exc:
                        print(f"[camera-edge] camera capture failed: {exc}", flush=True)

            capture_pressed = pressed
            try:
                # Do not block the real-time Webots loop while inference is still running.
                result = outgoing.get_nowait()
            except Empty:
                continue

            try:
                payload = json.dumps(result, separators=(",", ":"), ensure_ascii=True).encode()
                radio_frames = list(encoder.encode_bytes(payload))
                edge_result = result["edge_result"]
                detections = edge_result["detections"]
                maximum_confidence = max((float(item["confidence"]) for item in detections), default=0.0)
                # Readable logs expose transport facts, not encryption keys or image bytes.
                print(
                    f"[lorawan-tx][edge-1] zone={result['camera_event'].get('zone', 'north-gate')} "
                    f"devaddr={CAMERA_LORAWAN_DEVICE.upper()} event={result['event_id'][:8]} "
                    f"payload={len(payload)}B fragments={len(radio_frames)}",
                    flush=True,
                )
                print(
                    f"[lorawan-payload][edge-1] object={edge_result['summary']} "
                    f"confidence={maximum_confidence:.1%} boxes={len(detections)} "
                    f"decision={result['offload']['selected_location']} image_ref=HTTP_URL",
                    flush=True,
                )
                for radio_frame in radio_frames:
                    emitter.send(radio_frame)
            except ValueError as exc:
                print(f"[camera-edge] could not send uplink: {exc}", flush=True)
    finally:
        # Publish offline state and stop Paho's network thread when Webots exits.
        service.publish_status("offline")
        service.client.disconnect()
        service.client.loop_stop()


if __name__ == "__main__":
    main()
