from __future__ import annotations

import argparse  # Defines optional mock-camera command-line controls.
import itertools  # Cycles through offline samples when --image cycle is selected.
import json  # Encodes camera event metadata for MQTT.
import time  # Spaces repeated mock events.
import uuid  # Gives every published event a unique identifier.
from datetime import datetime, timezone

import paho.mqtt.client as mqtt

from config import CLOUD_URL, DEMO_IMAGES, MQTT_HOST, MQTT_KEEPALIVE, MQTT_PORT, MQTT_QOS, sensor_topic


def main() -> None:
    """Publish camera-event metadata directly to MQTT for RGB pipeline testing."""
    parser = argparse.ArgumentParser(description="Publish RGB camera events through MQTT")
    parser.add_argument("--image", choices=[*DEMO_IMAGES, "cycle"], default="cycle")
    parser.add_argument("--count", type=int, default=0, help="0 runs until Ctrl+C")
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--camera-id", default="rgb-camera-01")
    parser.add_argument("--zone", default="north-gate")
    parser.add_argument("--broker-host", default=MQTT_HOST)
    parser.add_argument("--broker-port", type=int, default=MQTT_PORT)
    args = parser.parse_args()

    # The MQTT client represents a camera gateway, while the image itself stays at the cloud HTTP URL.
    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=f"mock-camera-{args.camera_id}",
        protocol=mqtt.MQTTv311,
    )
    client.connect(args.broker_host, args.broker_port, MQTT_KEEPALIVE)
    client.loop_start()
    sequence = itertools.cycle(DEMO_IMAGES)
    sent = 0
    try:
        while args.count == 0 or sent < args.count:
            # Either keep the requested sample fixed or move to the next built-in image key.
            image_key = args.image if args.image != "cycle" else next(sequence)
            image_file = DEMO_IMAGES[image_key]["file"]
            event = {
                "event_id": str(uuid.uuid4()),
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "camera_id": args.camera_id,
                "zone": args.zone,
                "image_name": DEMO_IMAGES[image_key]["title"],
                "image_url": f"{CLOUD_URL}/static/{image_file}",
                "source": "sample",
            }
            # Publish only neutral metadata plus image URL; raw RGB bytes are never placed in MQTT.
            info = client.publish(sensor_topic(args.camera_id), json.dumps(event), qos=MQTT_QOS)
            info.wait_for_publish(timeout=5)
            print(f"[camera] published {image_key} image event", flush=True)
            sent += 1
            if args.count == 0 or sent < args.count:
                time.sleep(max(0.5, args.interval))
    except KeyboardInterrupt:
        pass
    finally:
        # Release the background Paho networking loop on normal exit or Ctrl+C.
        client.disconnect()
        client.loop_stop()


if __name__ == "__main__":
    main()
