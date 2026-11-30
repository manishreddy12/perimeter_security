# Quick Demo Runbook

## Start

```powershell
cd <project-folder>
.\myenv\Scripts\python.exe run_demo.py --webots
```

Wait for the launcher ready message, then open <http://127.0.0.1:8000>.

On a headless or remote Windows desktop, set `$env:PERIMETER_WEBOTS_NO_RENDERING = "1"` before starting to pass Webots' `--no-rendering` option. This machine still failed during display initialization, so this option alone may not resolve a Windows display or DPI error.

## Show the three models

1. Run a person or vehicle image in the dashboard: YOLO11n runs at the edge; YOLO11m runs in the cloud when selected by the offload rule.
2. Edge-2 sends one automatic vibration example per run. Press `V` in the focused Edge-2 Webots window for another requested event.
3. Use a paired-scenario button to send a sample and request a vibration event with the same correlation ID. This is staged metadata association; it does not transfer an object or impact between Webots worlds.

The [captured demo logs](DEMO_LOGS.md) show actual launcher, inference, and MQTT output from this workspace.

## MQTT subscriber

In another PowerShell window:

```powershell
.\myenv\Scripts\amqtt_sub.exe --url mqtt://127.0.0.1:1883 -q 1 `
  -t "perimeter/edge/+/result" `
  -t "perimeter/cloud/+/result" `
  -t "perimeter/alerts"
```

Stop the subscriber with `Ctrl+C`. Stop the demo with `Ctrl+C` in the launcher window.
