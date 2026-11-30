"""Webots Edge-2 controller: generate reproducible vibration windows and uplink CNN results."""

from __future__ import annotations

import json  # Serializes retained MQTT status documents.
import math  # Generates the synthetic vibration anomaly wave.
import sys  # Lets this nested Webots controller import project modules.
import time  # Measures local 1D-CNN inference latency.
import uuid  # Creates a unique ID for every vibration event.
from collections import deque
from queue import Empty, Queue
from datetime import datetime, timezone
from pathlib import Path

# Robot provides the simulation clock, keyboard trigger, and emitter used by this edge node.
from controller import Robot

# Webots runs this controller from its own folder, not the project root.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

# NumPy generates synthetic samples; Paho reports status; PyTorch runs local CPU inference.
import numpy as np
import paho.mqtt.client as mqtt
import torch

from config import (
    MQTT_HOST,
    MQTT_KEEPALIVE,
    MQTT_PORT,
    MQTT_QOS,
    PERIMETER_ZONE,
    VIBRATION_SCENARIO_TOPIC,
    VIBRATION_EDGE_ID,
    VIBRATION_EDGE_PROFILE,
    VIBRATION_LORAWAN_DEVICE,
    VIBRATION_MODEL_PATH,
    status_topic,
)
from gateway.radio import UplinkEncoder
from vibration.model import CLASS_NAMES, SAMPLE_RATE_HZ, WINDOW_SIZE, TinyVibrationCNN, parameter_count
from vibration.payload import encode_vibration_event


def now_iso() -> str:
    """Return a timezone-aware UTC timestamp for status and sensor events."""
    return datetime.now(timezone.utc).isoformat()


def status(state: str, processed: int, model: TinyVibrationCNN) -> dict[str, object]:
    """Build the retained dashboard status document for logical Edge-2."""
    return {
        "status": state,
        "component": "edge",
        "edge_id": VIBRATION_EDGE_ID,
        "source": "webots-vibration-sensor",
        "device": VIBRATION_EDGE_PROFILE["device"],
        "model": "Tiny 1D CNN",
        "model_parameters": parameter_count(model),
        "runtime": VIBRATION_EDGE_PROFILE["simulation"],
        "execution_host": VIBRATION_EDGE_PROFILE["execution_host"],
        "device_profile": VIBRATION_EDGE_PROFILE,
        "events_processed": processed,
        "timestamp": now_iso(),
    }


def on_scenario_command(client, userdata, message) -> None:
    """Queue a cloud-requested paired scenario for the next complete sensor window."""
    try:
        command = json.loads(message.payload.decode("utf-8"))
        correlation_id = str(command["correlation_id"])
        userdata.put(correlation_id)
        print(f"[vibration-edge] paired scenario queued pair={correlation_id[:8]}", flush=True)
    except (KeyError, UnicodeDecodeError, json.JSONDecodeError):
        print("[vibration-edge] ignored invalid paired-scenario command", flush=True)


def main() -> None:
    """Generate mock sensor windows, classify them locally, and uplink results."""
    torch.set_num_threads(1)  # Keeps the tiny simulated edge workload predictable.
    model = TinyVibrationCNN()
    # This checkpoint was trained on synthetic signals; weights_only avoids loading arbitrary objects.
    model.load_state_dict(torch.load(VIBRATION_MODEL_PATH, map_location="cpu", weights_only=True))
    model.eval()

    robot = Robot()
    timestep = int(robot.getBasicTimeStep())
    keyboard = robot.getKeyboard()
    keyboard.enable(timestep)
    emitter = robot.getDevice("uplink")
    # Edge-2 has its own logical LoRaWAN address and independent session-key environment variables.
    encoder = UplinkEncoder(
        VIBRATION_LORAWAN_DEVICE,
        "PERIMETER_VIBRATION_NWK_SKEY",
        "PERIMETER_VIBRATION_APP_SKEY",
    )

    # MQTT conveys retained device state; actual inference events first travel through simulated radio/UDP.
    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=VIBRATION_EDGE_ID,
        protocol=mqtt.MQTTv311,
    )
    # Commands force the next complete window anomalous and carry its camera correlation ID.
    scenario_queue: Queue[str] = Queue()
    client.user_data_set(scenario_queue)
    client.message_callback_add(VIBRATION_SCENARIO_TOPIC, on_scenario_command)
    processed = 0
    client.will_set(
        status_topic(VIBRATION_EDGE_ID),
        json.dumps(status("offline", processed, model)),
        qos=MQTT_QOS,
        retain=True,
    )
    client.connect(MQTT_HOST, MQTT_PORT, MQTT_KEEPALIVE)
    client.loop_start()
    client.subscribe(VIBRATION_SCENARIO_TOPIC, qos=MQTT_QOS)
    client.publish(
        status_topic(VIBRATION_EDGE_ID),
        json.dumps(status("online", processed, model)),
        qos=MQTT_QOS,
        retain=True,
    )

    # Collect a fixed 64-sample window, then buffer encoded frames to send one per Webots simulation step.
    samples: deque[float] = deque(maxlen=WINDOW_SIZE)
    radio_frames: deque[bytes] = deque()
    window_index = 0
    injecting = False
    manual_window_requested = False
    automatic_event_sent = False
    automatic_window = False
    active_correlation_id = None
    rng = np.random.default_rng(2026)  # Fixed seed makes the classroom demo repeatable.
    print(
        f"[vibration-edge] Tiny 1D CNN ready: {parameter_count(model)} parameters, "
        f"{VIBRATION_EDGE_PROFILE['memory_mb']} MB profile",
        flush=True,
    )

    try:
        while robot.step(timestep) != -1:
            if radio_frames:
                emitter.send(radio_frames.popleft())
            # V requests an anomaly in the next/current complete window.
            if keyboard.getKey() == ord("V"):
                manual_window_requested = True
                injecting = True
            if not samples:
                # Match one command to exactly one following synthetic window.
                try:
                    active_correlation_id = scenario_queue.get_nowait()
                except Empty:
                    active_correlation_id = None
                # Send one automatic anomaly per run; later windows send only when explicitly requested.
                automatic_window = not automatic_event_sent and window_index % 4 == 3
                if automatic_window:
                    automatic_event_sent = True
                injecting = bool(active_correlation_id) or manual_window_requested or automatic_window

            centered = float(rng.normal(0.0, 0.01))
            if injecting:
                # A stronger 8 Hz sine wave is mock sensor data, not a physical vibration model.
                centered += 0.55 * math.sin(2 * math.pi * 8.0 * len(samples) / SAMPLE_RATE_HZ)
            samples.append(centered)
            if len(samples) < WINDOW_SIZE:
                continue

            signal = np.asarray(samples, dtype=np.float32)
            signal -= signal.mean()
            tensor = torch.from_numpy(signal).view(1, 1, WINDOW_SIZE)
            started = time.perf_counter()
            with torch.no_grad():
                probabilities = torch.softmax(model(tensor), dim=1)[0]
            latency_ms = (time.perf_counter() - started) * 1000.0
            class_index = int(probabilities.argmax())
            classification = CLASS_NAMES[class_index]
            if not (active_correlation_id or manual_window_requested or automatic_window):
                # Keep the sensor/model running without flooding MQTT and radio with routine windows.
                samples.clear()
                window_index += 1
                continue
            event = {
                "event_type": "vibration",
                "event_id": str(uuid.uuid4()),
                "correlation_id": active_correlation_id,
                "timestamp": now_iso(),
                "edge_id": VIBRATION_EDGE_ID,
                "zone": PERIMETER_ZONE,
                "classification": classification,
                "confidence": round(float(probabilities[class_index]), 4),
                "rms_g": round(float(np.sqrt(np.mean(signal**2))), 4),
                "peak_g": round(float(np.max(np.abs(signal))), 4),
                "latency_ms": round(latency_ms, 3),
                "model": "Tiny 1D CNN",
                "model_parameters": parameter_count(model),
                "sample_rate_hz": SAMPLE_RATE_HZ,
                "window_samples": WINDOW_SIZE,
                "resource_profile": VIBRATION_EDGE_PROFILE,
            }
            # The payload codec selects compact fields and encodes them into fixed binary form.
            application_payload = encode_vibration_event(event)
            encoded_frames = list(encoder.encode_bytes(application_payload))
            radio_frames.extend(encoded_frames)
            print(
                f"[lorawan-tx][edge-2] zone={PERIMETER_ZONE} "
                f"devaddr={VIBRATION_LORAWAN_DEVICE.upper()} event={event['event_id'][:8]} "
                f"pair={str(active_correlation_id)[:8] if active_correlation_id else 'none'} "
                f"payload={len(application_payload)}B fragments={len(encoded_frames)}",
                flush=True,
            )
            print(
                f"[lorawan-payload][edge-2] anomaly="
                f"{'YES' if classification == 'vibration_anomaly' else 'NO'} "
                f"confidence={event['confidence']:.1%} rms={event['rms_g']:.4f}g "
                f"peak={event['peak_g']:.4f}g compact_hex={application_payload.hex().upper()}",
                flush=True,
            )
            processed += 1
            client.publish(
                status_topic(VIBRATION_EDGE_ID),
                json.dumps(status("online", processed, model)),
                qos=MQTT_QOS,
                retain=True,
            )
            print(
                f"[vibration-edge] window {window_index + 1} -> {classification} "
                f"({event['confidence']:.0%}, {latency_ms:.2f} ms) model=TinyVibrationCNN "
                f"pair={str(active_correlation_id)[:8] if active_correlation_id else 'none'}",
                flush=True,
            )
            samples.clear()
            window_index += 1
            active_correlation_id = None
            manual_window_requested = False
            automatic_window = False
    finally:
        client.publish(
            status_topic(VIBRATION_EDGE_ID),
            json.dumps(status("offline", processed, model)),
            qos=MQTT_QOS,
            retain=True,
        )
        client.disconnect()
        client.loop_stop()


if __name__ == "__main__":
    main()
