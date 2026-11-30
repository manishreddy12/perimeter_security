# Architecture Note

Webots supplies simulated camera and vibration inputs. Its controllers run YOLO11n and TinyVibrationCNN on the host CPU. The cloud service runs YOLO11m only when requested by the RGB edge.

The current gateway and radio code demonstrates compact encrypted result transport, fragmentation, and local handoff. It does not simulate LoRa RF or a full LoRaWAN network. A future ElLoRa/OMNeT++ or other LoRaWAN simulator should own the radio/network behavior; the application server can remain the MQTT/HTTP consumer and dashboard.

Images stay on HTTP. Only compact inference results and event metadata should use the constrained LoRaWAN link.
