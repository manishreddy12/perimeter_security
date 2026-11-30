# Architecture at a Glance

## Runtime paths

```text
Camera image -> HTTP URL -> edge YOLO11n -> result over MQTT or simulated radio
Vibration samples -> TinyVibrationCNN -> compact result over simulated radio
Decoded edge results -> cloud app -> optional YOLO11m -> SQLite/dashboard
```

The MQTT broker and cloud run locally. Webots mode starts two separate worlds and a local simulated gateway/network-server path. The worlds do not share physical state. Paired dashboard actions send an image sample and a forced synthetic vibration event with a shared correlation ID.

## Models and limits

- YOLO11n: edge image detection, laptop CPU.
- TinyVibrationCNN: 64 synthetic samples per window, laptop CPU.
- YOLO11m: conditional cloud verification, laptop CPU.

Webots does not emulate Jetson compute or LoRa RF. The vibration signal is synthetic. MQTT carries image URLs and event metadata; JPEG bytes use HTTP. The current radio framing is a software demonstration.

## Main services

| Role | Entry point |
|---|---|
| Launcher | `run_demo.py` |
| MQTT broker | `broker/app.py` |
| RGB edge | `edge/app.py` |
| Cloud API, inference, database | `cloud/app.py` |
| Radio framing and network server | `gateway/` |
| Webots controllers | `webots/controllers/` |

LoRaWAN simulator integration is a future architecture step; see the short [architecture note](ARCHITECTURE_MAPPING.md).
