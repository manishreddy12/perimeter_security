"""Receive gateway UDP frames, decode complete uplinks, and publish events to MQTT."""

import json  # Serializes reconstructed events for MQTT publication.
import socket  # Receives the localhost UDP backhaul sent by Webots gateway relays.

# Paho publishes validated application events; project codecs restore camera/vibration formats.
import paho.mqtt.client as mqtt

from config import (
    CAMERA_LORAWAN_DEVICE,
    EDGE_ID,
    MQTT_HOST,
    MQTT_KEEPALIVE,
    MQTT_PORT,
    MQTT_QOS,
    VIBRATION_EDGE_ID,
    VIBRATION_LORAWAN_DEVICE,
    edge_topic,
)
from gateway.radio import UplinkDecoder
from vibration.payload import decode_vibration_event


def main():
    """Bridge simulated-radio UDP frames to decoded MQTT application events."""
    # Convert configured hexadecimal addresses once for fast frame-to-decoder lookup.
    camera_device = bytes.fromhex(CAMERA_LORAWAN_DEVICE)
    vibration_device = bytes.fromhex(VIBRATION_LORAWAN_DEVICE)
    # Camera uses JSON application data; vibration remains binary until its compact codec decodes it.
    decoders = {
        camera_device: UplinkDecoder(CAMERA_LORAWAN_DEVICE),
        vibration_device: UplinkDecoder(
            VIBRATION_LORAWAN_DEVICE,
            "PERIMETER_VIBRATION_NWK_SKEY",
            "PERIMETER_VIBRATION_APP_SKEY",
            json_payload=False,
        ),
    }
    # The network server is an MQTT publisher after it has validated an uplink.
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.connect(MQTT_HOST, MQTT_PORT, MQTT_KEEPALIVE)
    client.loop_start()
    # Counts frames per currently reconstructed event for readable terminal evidence.
    fragment_counts = {camera_device: 0, vibration_device: 0}
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as backhaul:
            backhaul.bind(("127.0.0.1", 16803))
            print("[network] gateway backhaul listening on UDP 16803", flush=True)
            while True:
                # The UDP source address is not needed because this demo binds gateway traffic to localhost.
                frame, _ = backhaul.recvfrom(1024)
                try:
                    # Device address bytes identify which independent keys/decoder apply to this frame.
                    device = frame[1:5]
                    decoder = decoders.get(device)
                    if decoder is not None:
                        fragment_counts[device] += 1
                    event = decoder.decode(frame) if decoder is not None else None
                    # Restore human-readable vibration metadata from its compact binary application payload.
                    if event is not None and device == vibration_device:
                        event = decode_vibration_event(event)
                    if event is not None:
                        # A non-None event means reassembly completed; reset the count for the next event.
                        fragments = fragment_counts[device]
                        fragment_counts[device] = 0
                        # Camera retains its event-provided edge ID; vibration is fixed to its own identity.
                        edge_id = str(event.get("edge_id", EDGE_ID))
                        if event.get("event_type") == "vibration":
                            edge_id = VIBRATION_EDGE_ID
                            print(
                                f"[lorawan-rx][edge-2] zone={event['zone']} "
                                f"event={event['event_id'][:8]} fragments={fragments} "
                                f"pair={str(event.get('correlation_id') or 'none')[:8]} "
                                f"anomaly={'YES' if event['classification'] == 'vibration_anomaly' else 'NO'} "
                                f"confidence={event['confidence']:.1%} rms={event['rms_g']:.4f}g",
                                flush=True,
                            )
                        else:
                            edge_result = event["edge_result"]
                            print(
                                f"[lorawan-rx][edge-1] "
                                f"zone={event['camera_event'].get('zone', 'north-gate')} "
                                f"event={event['event_id'][:8]} fragments={fragments} "
                                f"pair={str(event.get('camera_event', {}).get('correlation_id') or 'none')[:8]} "
                                f"object={edge_result['summary']} boxes={len(edge_result['detections'])} "
                                f"decision={event['offload']['selected_location']}",
                                flush=True,
                            )
                        # Publish the reconstructed, decoded event into the normal cloud MQTT path.
                        mqtt_topic = edge_topic(edge_id)
                        info = client.publish(mqtt_topic, json.dumps(event), qos=MQTT_QOS)
                        info.wait_for_publish(timeout=5)
                        if info.is_published():
                            print(
                                f"[network] event={event['event_id'][:8]} -> MQTT {mqtt_topic}",
                                flush=True,
                            )
                        else:
                            print("[network] MQTT did not acknowledge the uplink", flush=True)
                except (ValueError, RuntimeError) as exc:
                    # Invalid MIC, ordering, payload, or MQTT failures are visible but do not stop the server.
                    print(f"[network] uplink failed: {exc}", flush=True)
    finally:
        # Disconnect cleanly when the launcher terminates this process.
        client.disconnect()
        client.loop_stop()


if __name__ == "__main__":
    main()

