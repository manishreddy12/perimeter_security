"""Cloud-side Flask API, MQTT result consumer, annotation, and SQLite persistence."""

from __future__ import annotations

# Standard-library tools handle JSON, persistence, synchronization, timestamps, and event IDs.
import base64
import json
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

# OpenCV/NumPy decode, resize, draw, and encode image data; Paho and requests handle MQTT/HTTP.
import cv2
import numpy as np
import paho.mqtt.client as mqtt
import requests
# Flask provides the dashboard/API response types; YOLO performs cloud-stage verification.
from flask import Flask, Response, jsonify, render_template, request, url_for
from ultralytics import YOLO
from werkzeug.utils import secure_filename

# Shared settings keep cloud routes, workers, and MQTT topics in sync.
from config import (
    ALERT_TOPIC,
    ANIMAL_CLASSES,
    CLOUD_HOST,
    CLOUD_MODEL_PATH,
    CLOUD_PORT,
    DATABASE_PATH,
    DEMO_IMAGES,
    DEMO_SCENARIOS,
    EDGE_ID,
    EDGE_RESULT_TOPIC,
    MQTT_HOST,
    MQTT_KEEPALIVE,
    MQTT_PORT,
    MQTT_QOS,
    PERIMETER_ZONE,
    PERSON_CLASSES,
    SECURITY_CLASSES,
    STATUS_TOPIC,
    VEHICLE_CLASSES,
    VIBRATION_EDGE_ID,
    VIBRATION_SCENARIO_TOPIC,
    sensor_topic,
    status_topic,
)


# Browser-upload guardrail and in-memory cache size; uploads deliberately do not persist after restart.
MAX_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_STORED_UPLOADS = 20

# Flask owns HTTP/dashboard endpoints while MQTT receives edge results asynchronously.
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024
mqtt_client: mqtt.Client | None = None
cloud_model: YOLO | None = None
broker_connected = threading.Event()
status_lock = threading.Lock()
component_status: dict[str, dict[str, Any]] = {}
upload_lock = threading.Lock()
uploaded_images: OrderedDict[str, tuple[bytes, str]] = OrderedDict()


def now_iso() -> str:
    """Return a UTC timestamp stored with cloud-side records and status events."""
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def connect_db() -> Iterator[sqlite3.Connection]:
    """Open one transaction-scoped SQLite connection and always close it afterwards."""
    connection = sqlite3.connect(DATABASE_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def create_events_table(connection: sqlite3.Connection) -> None:
    """Create storage for completed RGB detection results if it does not already exist."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                received_at TEXT NOT NULL,
                image_name TEXT NOT NULL,
                image_url TEXT NOT NULL,
                image_source TEXT NOT NULL,
                zone TEXT NOT NULL DEFAULT 'north-gate',
                correlation_id TEXT,
                edge_summary TEXT NOT NULL,
                edge_detections TEXT NOT NULL,
                final_summary TEXT NOT NULL,
                final_detections TEXT NOT NULL,
                execution_location TEXT NOT NULL,
                reason TEXT NOT NULL,
                edge_latency_ms REAL NOT NULL,
                cloud_latency_ms REAL NOT NULL,
                alert INTEGER NOT NULL,
                sensor_readings TEXT NOT NULL DEFAULT '{}',
                annotated_image TEXT NOT NULL
            )
        """
    )


def create_vibration_events_table(connection: sqlite3.Connection) -> None:
    """Create storage for decoded compact vibration uplinks."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS vibration_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                received_at TEXT NOT NULL,
                edge_id TEXT NOT NULL,
                zone TEXT NOT NULL,
                correlation_id TEXT,
                classification TEXT NOT NULL,
                confidence REAL NOT NULL,
                rms_g REAL NOT NULL,
                peak_g REAL NOT NULL,
                latency_ms REAL NOT NULL,
                model TEXT NOT NULL,
                model_parameters INTEGER NOT NULL,
                sample_rate_hz REAL NOT NULL,
                window_samples INTEGER NOT NULL,
                resource_profile TEXT NOT NULL,
                alert INTEGER NOT NULL
            )
        """
    )


def initialize_database() -> None:
    """Create/migrate local tables and discard non-durable upload event records."""
    with connect_db() as connection:
        create_vibration_events_table(connection)
        vibration_columns = {
            str(row["name"])
            for row in connection.execute("PRAGMA table_info(vibration_events)").fetchall()
        }
        if vibration_columns and "zone" not in vibration_columns:
            connection.execute(
                "ALTER TABLE vibration_events ADD COLUMN zone TEXT NOT NULL "
                f"DEFAULT '{PERIMETER_ZONE}'"
            )
        columns = {
            str(row["name"]) for row in connection.execute("PRAGMA table_info(events)").fetchall()
        }
        if columns and "expected_label" in columns:
            connection.execute("ALTER TABLE events RENAME TO events_legacy")
            create_events_table(connection)
            connection.execute(
                """
                INSERT INTO events (
                    id, event_id, received_at, image_name, image_url, image_source,
                    edge_summary, edge_detections, final_summary, final_detections,
                    execution_location, reason, edge_latency_ms, cloud_latency_ms,
                    alert, annotated_image
                )
                SELECT
                    id, event_id, received_at, image_name, image_url, 'sample',
                    edge_summary, edge_detections, final_summary, final_detections,
                    execution_location, reason, edge_latency_ms, cloud_latency_ms,
                    alert, annotated_image
                FROM events_legacy
                """
            )
            connection.execute("DROP TABLE events_legacy")
        else:
            create_events_table(connection)
            if columns and "sensor_readings" not in columns:
                connection.execute("ALTER TABLE events ADD COLUMN sensor_readings TEXT NOT NULL DEFAULT '{}'")
            if columns and "zone" not in columns:
                connection.execute(
                    "ALTER TABLE events ADD COLUMN zone TEXT NOT NULL "
                    f"DEFAULT '{PERIMETER_ZONE}'"
                )
        # Add optional pair IDs to existing databases without discarding prior event history.
        for table in ("events", "vibration_events"):
            table_columns = {
                str(row["name"])
                for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if "correlation_id" not in table_columns:
                connection.execute(f"ALTER TABLE {table} ADD COLUMN correlation_id TEXT")
        # Browser uploads are intentionally in memory and disappear on restart.
        connection.execute("DELETE FROM events WHERE image_source='upload'")


def insert_event(record: dict[str, Any]) -> None:
    """Insert or replace one final RGB record by its stable event ID."""
    columns = list(record)
    with connect_db() as connection:
        connection.execute(
            f"INSERT OR REPLACE INTO events ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)})",
            [record[name] for name in columns],
        )


def recent_events(limit: int = 20) -> list[dict[str, Any]]:
    """Read newest RGB records and restore JSON/database primitives for the dashboard."""
    with connect_db() as connection:
        rows = connection.execute(
            "SELECT * FROM events ORDER BY id DESC LIMIT ?", (max(1, min(limit, 50)),)
        ).fetchall()
    events = []
    for row in rows:
        event = dict(row)
        event["edge_detections"] = json.loads(event["edge_detections"])
        event["final_detections"] = json.loads(event["final_detections"])
        event["sensor_readings"] = json.loads(event["sensor_readings"])
        event["alert"] = bool(event["alert"])
        events.append(event)
    return events


def insert_vibration_event(payload: dict[str, Any]) -> dict[str, Any]:
    """Persist one decoded Edge-2 window and derive its alert state."""
    classification = str(payload["classification"])
    record = {
        "event_id": str(payload["event_id"]),
        "received_at": now_iso(),
        "edge_id": str(payload["edge_id"]),
        "zone": str(payload.get("zone", PERIMETER_ZONE)),
        "correlation_id": payload.get("correlation_id"),
        "classification": classification,
        "confidence": float(payload["confidence"]),
        "rms_g": float(payload["rms_g"]),
        "peak_g": float(payload["peak_g"]),
        "latency_ms": float(payload["latency_ms"]),
        "model": str(payload["model"]),
        "model_parameters": int(payload["model_parameters"]),
        "sample_rate_hz": float(payload["sample_rate_hz"]),
        "window_samples": int(payload["window_samples"]),
        "resource_profile": json.dumps(payload["resource_profile"]),
        "alert": int(classification == "vibration_anomaly"),
    }
    columns = list(record)
    with connect_db() as connection:
        connection.execute(
            f"INSERT OR REPLACE INTO vibration_events ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)})",
            [record[name] for name in columns],
        )
    return {**record, "resource_profile": payload["resource_profile"], "alert": bool(record["alert"])}


def recent_vibration_events(limit: int = 20) -> list[dict[str, Any]]:
    """Read recent vibration records, restoring JSON profile and boolean alert fields."""
    with connect_db() as connection:
        rows = connection.execute(
            "SELECT * FROM vibration_events ORDER BY id DESC LIMIT ?",
            (max(1, min(limit, 50)),),
        ).fetchall()
    events = []
    for row in rows:
        event = dict(row)
        event["resource_profile"] = json.loads(event["resource_profile"])
        event["alert"] = bool(event["alert"])
        events.append(event)
    return events


def recent_correlations(limit: int = 20) -> list[dict[str, Any]]:
    """Return only camera/vibration rows that share a paired-scenario ID."""
    with connect_db() as connection:
        rows = connection.execute(
            """
            SELECT c.correlation_id, c.received_at AS camera_received_at,
                   c.event_id AS camera_event_id, c.image_name, c.final_summary,
                   c.alert AS camera_alert, v.received_at AS vibration_received_at,
                   v.event_id AS vibration_event_id, v.classification,
                   v.confidence, v.alert AS vibration_alert
            FROM events AS c
            JOIN vibration_events AS v USING (correlation_id)
            WHERE c.correlation_id IS NOT NULL
            ORDER BY c.id DESC LIMIT ?
            """,
            (max(1, min(limit, 50)),),
        ).fetchall()
    return [dict(row) for row in rows]


def load_image(image_url: str) -> np.ndarray:
    """Download one JPEG/PNG URL and decode it into OpenCV BGR pixels."""
    response = requests.get(image_url, timeout=10)
    response.raise_for_status()
    image = cv2.imdecode(np.frombuffer(response.content, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError(f"Could not decode image from {image_url}")
    return image


def security_detections(result) -> list[dict[str, object]]:
    """Keep only perimeter-relevant YOLO boxes in a JSON-friendly shape."""
    detections: list[dict[str, object]] = []
    if result.boxes is None:
        return detections
    for box in result.boxes:
        class_name = str(result.names[int(box.cls.item())])
        if class_name in SECURITY_CLASSES:
            detections.append(
                {
                    "class": class_name,
                    "confidence": round(float(box.conf.item()), 4),
                    "bbox": [round(float(value), 1) for value in box.xyxy[0].tolist()],
                }
            )
    return detections


def summarize(detections: list[dict[str, object]]) -> str:
    """Apply vehicle, person, animal priority to selected detection classes."""
    classes = {str(item["class"]) for item in detections}
    if classes & VEHICLE_CLASSES:
        return "vehicle"
    if classes & PERSON_CLASSES:
        return "person"
    if classes & ANIMAL_CLASSES:
        return "animal"
    return "normal"


def annotate(image: np.ndarray, detections: list[dict[str, object]], model_name: str) -> str:
    """Draw selected boxes and return the final JPEG as Base64 for the browser."""
    colors = {"person": (60, 60, 230), "vehicle": (20, 150, 245), "animal": (70, 180, 70)}
    for detection in detections:
        class_name = str(detection["class"])
        group = "person" if class_name in PERSON_CLASSES else "vehicle" if class_name in VEHICLE_CLASSES else "animal"
        color = colors[group]
        x1, y1, x2, y2 = [int(value) for value in detection["bbox"]]
        cv2.rectangle(image, (x1, y1), (x2, y2), color, 3)
        label = f"{class_name} {float(detection['confidence']):.0%}"
        cv2.putText(image, label, (x1, max(25, y1 - 8)), cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2)
    cv2.putText(image, model_name, (16, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.75, (255, 255, 255), 2)
    ok, encoded = cv2.imencode(".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
    if not ok:
        raise RuntimeError("Could not encode annotated image")
    return base64.b64encode(encoded.tobytes()).decode("ascii")


def run_cloud_inference(image_url: str) -> tuple[list[dict[str, object]], float, str]:
    """Run the larger YOLO11m model only for events the edge offloads."""
    if cloud_model is None:
        raise RuntimeError("Cloud model is not loaded")
    image = load_image(image_url)
    started = time.perf_counter()
    result = cloud_model.predict(image, imgsz=640, conf=0.25, device="cpu", verbose=False)[0]
    latency_ms = (time.perf_counter() - started) * 1000.0
    print(f"[cloud-inference] model=YOLO11m latency={latency_ms:.2f} ms", flush=True)
    detections = security_detections(result)
    return detections, round(latency_ms, 2), annotate(image, detections, "Cloud YOLO11m")


def process_edge_result(payload: dict[str, Any]) -> dict[str, Any]:
    """Choose cloud rerun or accepted edge result, annotate it, and store the final RGB event."""
    camera_event = payload["camera_event"]
    edge_result = payload["edge_result"]
    selected = payload["offload"]["selected_location"]
    edge_detections = list(edge_result["detections"])
    if selected == "cloud":
        final_detections, cloud_latency, annotated_image = run_cloud_inference(camera_event["image_url"])
        final_summary = summarize(final_detections)
    else:
        image = load_image(camera_event["image_url"])
        final_detections = edge_detections
        cloud_latency = 0.0
        final_summary = str(edge_result["summary"])
        annotated_image = annotate(image, final_detections, "Edge YOLO11n")

    alert = final_summary in {"person", "vehicle"}
    record = {
        "event_id": str(payload["event_id"]),
        "received_at": now_iso(),
        "image_name": str(camera_event["image_name"]),
        "image_url": str(camera_event["image_url"]),
        "image_source": str(camera_event.get("source", "camera")),
        "zone": str(camera_event.get("zone", PERIMETER_ZONE)),
        "correlation_id": camera_event.get("correlation_id"),
        "sensor_readings": json.dumps(camera_event.get("sensor_readings", {})),
        "edge_summary": str(edge_result["summary"]),
        "edge_detections": json.dumps(edge_detections),
        "final_summary": final_summary,
        "final_detections": json.dumps(final_detections),
        "execution_location": selected,
        "reason": str(payload["offload"]["reason"]),
        "edge_latency_ms": float(edge_result["latency_ms"]),
        "cloud_latency_ms": cloud_latency,
        "alert": int(alert),
        "annotated_image": annotated_image,
    }
    insert_event(record)
    return {
        "event_id": record["event_id"],
        "correlation_id": record["correlation_id"],
        "zone": record["zone"],
        "final_summary": final_summary,
        "execution_location": selected,
        "alert": alert,
    }


def cloud_status(state: str) -> dict[str, object]:
    """Build cloud runtime metadata retained on the MQTT status topic."""
    return {
        "status": state,
        "component": "cloud",
        "model": "YOLO11m",
        "runtime": "laptop CPU",
        "timestamp": now_iso(),
    }


def on_mqtt_connect(client, userdata, flags, reason_code, properties) -> None:
    """Subscribe to result/status topics after the local broker accepts the cloud client."""
    if reason_code == 0:
        broker_connected.set()
        client.subscribe(EDGE_RESULT_TOPIC, qos=MQTT_QOS)
        client.subscribe(STATUS_TOPIC, qos=MQTT_QOS)
        client.publish(status_topic("cloud-laptop"), json.dumps(cloud_status("online")), qos=MQTT_QOS, retain=True)
        print(f"[cloud] YOLO11m subscribed to {EDGE_RESULT_TOPIC}", flush=True)


def on_mqtt_disconnect(client, userdata, disconnect_flags, reason_code, properties) -> None:
    """Mark broker connectivity unavailable until Paho reconnects this client."""
    broker_connected.clear()


def on_mqtt_message(client, userdata, message) -> None:
    """Route retained statuses, Edge-2 vibration payloads, and Edge-1 RGB results."""
    try:
        payload = json.loads(message.payload.decode("utf-8"))
        if message.topic.startswith("perimeter/status/"):
            with status_lock:
                component_status[message.topic.split("/")[2]] = payload
            return
        event_id = str(payload.get("event_id", ""))
        if payload.get("event_type") == "vibration":
            with connect_db() as connection:
                exists = connection.execute(
                    "SELECT 1 FROM vibration_events WHERE event_id=?", (event_id,)
                ).fetchone()
            if exists:
                return
            result = insert_vibration_event(payload)
            if result["alert"]:
                client.publish(ALERT_TOPIC, json.dumps(result), qos=MQTT_QOS)
            print(
                f"[cloud] vibration {event_id[:8]} zone={result['zone']} "
                f"-> {result['classification']} "
                f"({result['confidence']:.0%}) "
                f"pair={str(result.get('correlation_id') or 'none')[:8]}",
                flush=True,
            )
            return
        with connect_db() as connection:
            if connection.execute("SELECT 1 FROM events WHERE event_id=?", (event_id,)).fetchone():
                return
        result = process_edge_result(payload)
        client.publish(f"perimeter/cloud/{EDGE_ID}/result", json.dumps(result), qos=MQTT_QOS)
        if result["alert"]:
            client.publish(ALERT_TOPIC, json.dumps(result), qos=MQTT_QOS)
        print(
            f"[cloud] {event_id[:8]} zone={result['zone']} "
            f"-> {result['execution_location']} -> "
            f"{result['final_summary']}{' ALERT' if result['alert'] else ''} "
            f"pair={str(result.get('correlation_id') or 'none')[:8]}",
            flush=True,
        )
    except Exception as exc:
        print(f"[cloud] failed to process edge result: {exc}", flush=True)


def start_mqtt() -> None:
    """Configure Paho callbacks and wait briefly for the broker connection at startup."""
    global mqtt_client
    mqtt_client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id="perimeter-cloud-laptop",
        protocol=mqtt.MQTTv311,
    )
    mqtt_client.on_connect = on_mqtt_connect
    mqtt_client.on_disconnect = on_mqtt_disconnect
    mqtt_client.on_message = on_mqtt_message
    mqtt_client.connect_async(MQTT_HOST, MQTT_PORT, MQTT_KEEPALIVE)
    mqtt_client.loop_start()
    if not broker_connected.wait(10):
        raise RuntimeError("Cloud could not connect to the MQTT broker")


@app.get("/")
def dashboard():
    """Serve the single-page dashboard shell; JavaScript fetches dynamic data separately."""
    return render_template("index.html")


@app.errorhandler(413)
def upload_too_large(error):
    """Return a JSON error when Flask rejects an oversized multipart request."""
    return jsonify({"error": "Image is too large. Maximum upload size is 8 MB."}), 413


@app.get("/uploads/<upload_id>")
def serve_uploaded_image(upload_id: str):
    """Expose a temporary in-memory JPEG so edge/cloud workers can download it by URL."""
    with upload_lock:
        stored = uploaded_images.get(upload_id)
    if stored is None:
        return jsonify({"error": "Uploaded image is no longer available"}), 404
    image_bytes, _ = stored
    return Response(
        image_bytes,
        mimetype="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/health")
def health():
    """Provide the launcher's simple readiness probe without triggering inference."""
    return jsonify({"status": "ok", "mqtt": broker_connected.is_set(), "model": "YOLO11m"})


@app.get("/api/status")
def status():
    """Return the latest retained status known for MQTT, both edges, and cloud."""
    with status_lock:
        edge = component_status.get(EDGE_ID, {"status": "unreachable", "model": "YOLO11n"})
        vibration_edge = component_status.get(
            VIBRATION_EDGE_ID,
            {"status": "unreachable", "model": "Tiny 1D CNN"},
        )
    return jsonify(
        {
            "mqtt_broker": {"status": "ok" if broker_connected.is_set() else "unreachable"},
            "edge": edge,
            "vibration_edge": vibration_edge,
            "cloud": cloud_status("online"),
        }
    )


@app.get("/api/images")
def images():
    """List neutral built-in sample image metadata for dashboard cards."""
    items = []
    for key, details in DEMO_IMAGES.items():
        items.append({"key": key, **details, "url": url_for("static", filename=details["file"])})
    return jsonify({"images": items})


@app.get("/api/events")
def events():
    """Return recent RGB records for browser polling only."""
    try:
        limit = int(request.args.get("limit", "12"))
    except ValueError:
        limit = 12
    return jsonify({"events": recent_events(limit)})


@app.get("/api/vibration-events")
def vibration_events():
    """Return recent Edge-2 records for browser polling only."""
    try:
        limit = int(request.args.get("limit", "12"))
    except ValueError:
        limit = 12
    return jsonify({"events": recent_vibration_events(limit)})


@app.get("/api/correlations")
def correlations():
    """Expose completed paired scenarios by joining their sensor rows on correlation ID."""
    return jsonify({"events": recent_correlations()})


@app.get("/api/scenarios")
def scenarios():
    """List the small set of camera samples that can be paired with a forced vibration window."""
    return jsonify({
        "scenarios": [
            {
                "key": key,
                "title": scenario["title"],
                "image_url": url_for("static", filename=DEMO_IMAGES[scenario["image"]]["file"]),
            }
            for key, scenario in DEMO_SCENARIOS.items()
        ]
    })


@app.post("/api/run")
def run_image():
    """Turn a chosen built-in image into a camera MQTT event and respond immediately."""
    if mqtt_client is None or not broker_connected.is_set():
        return jsonify({"error": "MQTT broker is unavailable"}), 503
    body = request.get_json(silent=True) or {}
    image_key = str(body.get("image", ""))
    if image_key not in DEMO_IMAGES:
        return jsonify({"error": "Choose one of the provided demonstration images"}), 400
    details = DEMO_IMAGES[image_key]
    relative_url = url_for("static", filename=details["file"])
    camera_event = {
        "event_id": str(uuid.uuid4()),
        "timestamp": now_iso(),
        "camera_id": "rgb-camera-01",
        "zone": PERIMETER_ZONE,
        "image_name": details["title"],
        "image_url": request.host_url.rstrip("/") + relative_url,
        "source": "sample",
    }
    info = mqtt_client.publish(sensor_topic("rgb-camera-01"), json.dumps(camera_event), qos=MQTT_QOS)
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        return jsonify({"error": "Could not publish the image event"}), 503
    return jsonify({"queued": True, "event_id": camera_event["event_id"]}), 202


@app.post("/api/scenario")
def run_scenario():
    """Queue a camera sample and a forced vibration window with one shared correlation ID."""
    if mqtt_client is None or not broker_connected.is_set():
        return jsonify({"error": "MQTT broker is unavailable"}), 503
    edge_state = component_status.get(VIBRATION_EDGE_ID, {})
    if edge_state.get("status") != "online" or edge_state.get("source") != "webots-vibration-sensor":
        return jsonify({"error": "Paired scenarios require the Webots vibration edge"}), 409
    body = request.get_json(silent=True) or {}
    scenario = DEMO_SCENARIOS.get(str(body.get("scenario", "")))
    if scenario is None:
        return jsonify({"error": "Choose one of the configured paired scenarios"}), 400

    correlation_id = str(uuid.uuid4())
    image = DEMO_IMAGES[scenario["image"]]
    image_url = request.host_url.rstrip("/") + url_for("static", filename=image["file"])
    camera_event = {
        "event_id": str(uuid.uuid4()),
        "correlation_id": correlation_id,
        "timestamp": now_iso(),
        "camera_id": "rgb-camera-01",
        "zone": PERIMETER_ZONE,
        "image_name": image["title"],
        "image_url": image_url,
        "source": "scenario",
    }
    command = {"correlation_id": correlation_id}
    vibration_info = mqtt_client.publish(
        VIBRATION_SCENARIO_TOPIC, json.dumps(command), qos=MQTT_QOS
    )
    camera_info = mqtt_client.publish(
        sensor_topic("rgb-camera-01"), json.dumps(camera_event), qos=MQTT_QOS
    )
    if vibration_info.rc != mqtt.MQTT_ERR_SUCCESS or camera_info.rc != mqtt.MQTT_ERR_SUCCESS:
        return jsonify({"error": "Could not queue both sides of the paired scenario"}), 503
    return jsonify({"queued": True, "correlation_id": correlation_id}), 202


@app.post("/api/upload")
def upload_image():
    """Handle a dashboard upload using the common in-memory image preparation flow."""
    return store_image("browser-upload")


@app.post("/api/webots/capture")
def webots_capture():
    """Accept a Webots camera frame and return metadata for its later radio-result correlation."""
    return store_image("webots-camera")


def store_image(camera_id: str):
    """Validate/re-encode an upload, retain it in memory, and create a neutral camera event."""
    if mqtt_client is None or not broker_connected.is_set():
        return jsonify({"error": "MQTT broker is unavailable"}), 503
    uploaded = request.files.get("image")
    if uploaded is None or not uploaded.filename:
        return jsonify({"error": "Choose a JPG, PNG, or WebP image"}), 400

    raw_bytes = uploaded.read(MAX_UPLOAD_BYTES + 1)
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        return jsonify({"error": "Image is too large. Maximum upload size is 8 MB."}), 413
    image = cv2.imdecode(np.frombuffer(raw_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        return jsonify({"error": "The selected file is not a readable image"}), 400

    height, width = image.shape[:2]
    largest_side = max(height, width)
    if largest_side > 1600:
        scale = 1600.0 / largest_side
        image = cv2.resize(
            image,
            (max(1, int(width * scale)), max(1, int(height * scale))),
            interpolation=cv2.INTER_AREA,
        )
    ok, encoded = cv2.imencode(".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
    if not ok:
        return jsonify({"error": "Could not prepare the image for inference"}), 400

    upload_id = uuid.uuid4().hex
    display_name = secure_filename(uploaded.filename)[:100] or "uploaded-image.jpg"
    with upload_lock:
        uploaded_images[upload_id] = (encoded.tobytes(), display_name)
        while len(uploaded_images) > MAX_STORED_UPLOADS:
            uploaded_images.popitem(last=False)

    relative_url = url_for("serve_uploaded_image", upload_id=upload_id)
    camera_event = {
        "event_id": str(uuid.uuid4()),
        "timestamp": now_iso(),
        "camera_id": camera_id,
        "zone": PERIMETER_ZONE,
        "image_name": display_name,
        "image_url": request.host_url.rstrip("/") + relative_url,
        "source": "upload",
    }
    if camera_id == "webots-camera":
        return jsonify(camera_event), 201
    info = mqtt_client.publish(
        sensor_topic(camera_id), json.dumps(camera_event), qos=MQTT_QOS
    )
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        with upload_lock:
            uploaded_images.pop(upload_id, None)
        return jsonify({"error": "Could not publish the uploaded image event"}), 503
    return jsonify(
        {
            "queued": True,
            "event_id": camera_event["event_id"],
            "image_name": display_name,
        }
    ), 202


@app.post("/api/reset")
def reset():
    """Clear generated demo database/cache state without changing source assets or models."""
    with connect_db() as connection:
        connection.execute("DELETE FROM events")
        connection.execute("DELETE FROM vibration_events")
    with upload_lock:
        uploaded_images.clear()
    return jsonify({"status": "cleared"})


def main() -> None:
    """Initialize persistence/model/MQTT, then run the threaded Flask application server."""
    global cloud_model
    initialize_database()
    print(f"[cloud] loading YOLO11m from {CLOUD_MODEL_PATH.name}", flush=True)
    cloud_model = YOLO(str(CLOUD_MODEL_PATH))
    start_mqtt()
    app.run(host=CLOUD_HOST, port=CLOUD_PORT, debug=False, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
