from __future__ import annotations

import argparse  # Defines optional standalone edge-worker settings.
import json  # Decodes MQTT camera events and encodes edge result envelopes.
import threading  # Protects model inference and records MQTT connection readiness.
import time  # Measures inference time and keeps the service process alive.
from datetime import datetime, timezone

import cv2
import numpy as np
import paho.mqtt.client as mqtt
import requests
from ultralytics import YOLO

from config import (
    ANIMAL_CLASSES,
    EDGE_ID,
    EDGE_MODEL_PATH,
    MQTT_HOST,
    MQTT_KEEPALIVE,
    MQTT_PORT,
    MQTT_QOS,
    PERSON_CLASSES,
    SECURITY_CLASSES,
    SENSOR_TOPIC,
    VEHICLE_CLASSES,
    edge_topic,
    status_topic,
)


def now_iso() -> str:
    """Return the current timezone-aware UTC timestamp for an event/status payload."""
    return datetime.now(timezone.utc).isoformat()


def load_image(image_url: str) -> np.ndarray:
    """Download an HTTP image URL and decode it into an OpenCV BGR array."""
    response = requests.get(image_url, timeout=10)
    response.raise_for_status()
    image = cv2.imdecode(np.frombuffer(response.content, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        # A successful HTTP response can still contain bytes OpenCV cannot decode as an image.
        raise ValueError(f"Could not decode image from {image_url}")
    return image


def security_detections(result) -> list[dict[str, object]]:
    """Keep only configured person, vehicle, and animal boxes from a YOLO result."""
    detections: list[dict[str, object]] = []
    if result.boxes is None:
        return detections
    for box in result.boxes:
        class_name = str(result.names[int(box.cls.item())])
        if class_name not in SECURITY_CLASSES:
            # Ignore COCO classes outside the perimeter-security demonstration scope.
            continue
        detections.append(
            {
                "class": class_name,
                "confidence": round(float(box.conf.item()), 4),
                "bbox": [round(float(value), 1) for value in box.xyxy[0].tolist()],
            }
        )
    return detections


def summarize(detections: list[dict[str, object]]) -> str:
    """Collapse retained boxes into one priority summary used by the offloading rule."""
    classes = {str(item["class"]) for item in detections}
    if classes & VEHICLE_CLASSES:
        return "vehicle"
    if classes & PERSON_CLASSES:
        return "person"
    if classes & ANIMAL_CLASSES:
        return "animal"
    return "normal"


def choose_location(summary: str, detections: list[dict[str, object]]) -> tuple[str, str]:
    """Apply the transparent hand-written edge-versus-cloud decision policy."""
    if summary in {"person", "vehicle"}:
        return "cloud", f"{summary} is security-sensitive and needs stronger verification"
    if detections and max(float(item["confidence"]) for item in detections) < 0.50:
        return "cloud", "edge detections have low confidence"
    return "edge", "edge result is sufficient for this event"


class EdgeVisionModel:
    """Own the lightweight YOLO11n model and serialize its CPU inference calls."""
    def __init__(self) -> None:
        print(f"[edge] loading YOLO11n from {EDGE_MODEL_PATH.name}", flush=True)
        self.model = YOLO(str(EDGE_MODEL_PATH))
        # A single model object is shared by MQTT callbacks, so only one prediction runs at a time.
        self.inference_lock = threading.Lock()

    def predict(self, image_url: str) -> dict[str, object]:
        """Download an event image then run the common frame-inference path."""
        return self.predict_frame(load_image(image_url))

    def predict_frame(self, image: np.ndarray) -> dict[str, object]:
        """Run YOLO11n at 416 px and return serializable security detections plus latency."""
        with self.inference_lock:
            started = time.perf_counter()
            # This is intentionally laptop CPU execution, not a physical Jetson performance measurement.
            result = self.model.predict(image, imgsz=416, conf=0.25, device="cpu", verbose=False)[0]
            latency_ms = (time.perf_counter() - started) * 1000.0
        detections = security_detections(result)
        return {
            "summary": summarize(detections),
            "detections": detections,
            "latency_ms": round(latency_ms, 2),
            "model": "YOLO11n",
            "input_size": 416,
        }


class EdgeService:
    """MQTT-facing RGB edge worker used directly or inside the Edge-1 Webots controller."""
    def __init__(
        self,
        broker_host: str,
        broker_port: int,
        source: str,
        publish_result=None,
        device_profile: dict[str, object] | None = None,
    ) -> None:
        self.source = source
        # Webots supplies a queue callback so radio code transmits results; default mode publishes MQTT directly.
        self.publish_result = publish_result
        self.device_profile = device_profile or {
            "device": "Logical edge service",
            "simulation": "Python process",
            "execution_host": "Windows laptop CPU",
        }
        self.model = EdgeVisionModel()
        self.processed = 0
        # Lets run() and the Webots controller wait until MQTT subscription/status publication succeeded.
        self.connected = threading.Event()
        self.client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"{EDGE_ID}-{source}",
            protocol=mqtt.MQTTv311,
        )
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message
        # If this client disappears unexpectedly, the broker retains this offline state for the dashboard.
        self.client.will_set(
            status_topic(EDGE_ID), json.dumps(self.status("offline")), qos=MQTT_QOS, retain=True
        )
        # The Paho network loop starts later; async connect prevents construction from blocking a Webots controller.
        self.client.connect_async(broker_host, broker_port, MQTT_KEEPALIVE)

    def status(self, state: str) -> dict[str, object]:
        """Build the retained dashboard/runtime-status document for this logical edge."""
        return {
            "status": state,
            "component": "edge",
            "edge_id": EDGE_ID,
            "source": self.source,
            "model": "YOLO11n",
            "device": self.device_profile["device"],
            "runtime": self.device_profile["simulation"],
            "execution_host": self.device_profile["execution_host"],
            "device_profile": self.device_profile,
            "events_processed": self.processed,
            "timestamp": now_iso(),
        }

    def publish_status(self, state: str = "online") -> None:
        """Publish retained edge availability and profile metadata to MQTT."""
        self.client.publish(
            status_topic(EDGE_ID), json.dumps(self.status(state)), qos=MQTT_QOS, retain=True
        )

    def on_connect(self, client, userdata, flags, reason_code, properties) -> None:
        """Subscribe to camera events after MQTT accepts this client connection."""
        if reason_code == 0:
            self.connected.set()
            client.subscribe(SENSOR_TOPIC, qos=MQTT_QOS)
            self.publish_status()
            print(f"[edge] YOLO11n subscribed to {SENSOR_TOPIC}", flush=True)

    def on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties) -> None:
        """Mark the worker unavailable until Paho reconnects it."""
        self.connected.clear()

    def on_message(self, client, userdata, message) -> None:
        """Validate one camera MQTT event, run YOLO11n, and report its edge result."""
        try:
            if not message.topic.startswith("perimeter/camera/"):
                # The client may observe unrelated broker traffic; only camera events are valid here.
                return
            event = json.loads(message.payload.decode("utf-8"))
            if "image_url" not in event or "event_id" not in event:
                print(f"[edge] ignored malformed camera event on {message.topic}", flush=True)
                return
            prediction = self.model.predict(str(event["image_url"]))
            self.report_result(event, prediction)
        except Exception as exc:
            print(f"[edge] failed to process image event: {exc}", flush=True)

    def report_result(self, event, prediction) -> None:
        """Wrap a prediction with decision/runtime metadata and send it to MQTT or Webots radio."""
        location, reason = choose_location(str(prediction["summary"]), prediction["detections"])
        result = {
            "event_id": event["event_id"],
            "timestamp": now_iso(),
            "camera_event": event,
            "edge_result": prediction,
            "offload": {"selected_location": location, "reason": reason},
            "edge_runtime": self.status("online"),
        }
        if self.publish_result is None:
            # Default MQTT-only mode sends the result straight to the cloud subscription.
            self.client.publish(edge_topic(), json.dumps(result), qos=MQTT_QOS)
        else:
            # Webots mode queues the envelope for the controller's encrypted radio uplink.
            self.publish_result(result)
        self.processed += 1
        self.publish_status()
        print(
            f"[edge] model=YOLO11n {event['image_name']} -> {prediction['summary']} -> {location} "
            f"({prediction['latency_ms']:.0f} ms) "
            f"pair={str(event.get('correlation_id') or 'none')[:8]}",
            flush=True,
        )

    def run(self) -> None:
        """Run the Paho MQTT loop until interrupted, then retain an offline status."""
        self.client.loop_start()
        if not self.connected.wait(10):
            # Starting without a camera subscription would make the launcher report a misleading ready state.
            raise RuntimeError("Edge could not connect to the MQTT broker")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            # Allow direct manual execution of this worker.
            pass
        finally:
            self.publish_status("offline")
            self.client.disconnect()
            self.client.loop_stop()


def main() -> None:
    """Parse standalone-worker options and run the default logical RGB edge."""
    parser = argparse.ArgumentParser(description="Run the simulated YOLO edge worker")
    parser.add_argument("--broker-host", default=MQTT_HOST)
    parser.add_argument("--broker-port", type=int, default=MQTT_PORT)
    parser.add_argument("--source", default="simulated-edge")
    args = parser.parse_args()
    EdgeService(args.broker_host, args.broker_port, args.source).run()


if __name__ == "__main__":
    main()
