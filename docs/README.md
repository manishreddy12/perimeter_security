# Perimeter Security Demo

This project demonstrates camera and vibration inference with a local cloud dashboard. The Webots mode uses a simulated scene and edge controllers; all neural-network inference currently runs on the host CPU.

## Start

```powershell
.\myenv\Scripts\python.exe run_demo.py --webots
```

Open <http://127.0.0.1:8000> after the launcher reports that the demo is running. Press `Ctrl+C` in the launcher terminal to stop it. Use `run_demo.py` without `--webots` for the RGB-only mode.

## Components

- Edge-1 runs YOLO11n on camera images.
- Edge-2 runs a small CNN on synthetic vibration windows.
- The local gateway/network-server path forwards compact results to the cloud app.
- The cloud app can run YOLO11m when the edge requests verification, then stores results in SQLite and shows them in the dashboard.

Camera JPEGs travel over HTTP. MQTT carries event metadata and image URLs, not image bytes. The current radio path is a software demonstration; it does not model LoRa RF behavior.

## Setup dependencies

Install the Python dependencies from the project root with `python -m pip install -r requirements.txt`. This installs the Flask, MQTT, image-processing, and Ultralytics packages; Ultralytics includes PyTorch and torchvision dependencies. The YOLO checkpoints, vibration checkpoint, and sample images are stored in the repository, so pip does not download them. Install Webots R2025a separately only when using `run_demo.py --webots`.

## Guides

- [Quick demo steps](DEMO_RUNBOOK.md)
- [Architecture and data paths](IMPLEMENTATION.md)
- [Captured terminal and MQTT output](DEMO_LOGS.md)
