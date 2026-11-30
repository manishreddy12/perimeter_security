# Image Transfer

For built-in samples, the browser sends a sample key to Flask. Flask publishes event metadata and the image URL over MQTT. The edge downloads the JPEG from that URL with HTTP. For uploads, Flask temporarily stores a converted JPEG and publishes its temporary URL. Webots camera frames also reach Flask by HTTP.

MQTT and the simulated radio do not carry JPEG bytes. The radio path carries compact inference results. See [DEMO_LOGS.md](DEMO_LOGS.md) for an example.
