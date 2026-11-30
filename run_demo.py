from __future__ import annotations  # Lets us use modern type hints without runtime issues.

import argparse  # Reads the optional --webots command-line flag.
import os  # Reads/sets environment variables shared with child processes.
import secrets  # Generates cryptographically random per-run LoRaWAN session keys.
import signal  # Changes Ctrl+C handling while the launcher is shutting down.
import shutil  # Looks for webots.exe on PATH.
import subprocess  # Starts and stops the broker, cloud, edge, and Webots processes.
import sys  # Reuses the same Python interpreter that launched this script.
import time  # Provides timeout and polling timers.
from pathlib import Path

import requests  # Polls the Flask cloud health and status endpoints.
import paho.mqtt.client as mqtt  # Performs a small broker-readiness connection check.

from config import (
    CLOUD_MODEL_PATH,  # Required YOLO11m checkpoint for cloud verification.
    CLOUD_URL,  # Base URL used by the readiness probes and displayed to the user.
    EDGE_MODEL_PATH,  # Required YOLO11n checkpoint for RGB edge inference.
    MQTT_HOST,  # Broker address used by the readiness probe and startup summary.
    MQTT_PORT,  # Broker port used by the readiness probe and startup summary.
    VIBRATION_EDGE_ID,  # Shared ID for the vibration service; kept for launcher/config consistency.
    VIBRATION_MODEL_PATH,  # Required tiny 1D-CNN checkpoint in Webots mode.
)


# Absolute project directory. All child processes start here so imports and relative assets work.
ROOT = Path(__file__).resolve().parent
# Generated local directory for Ultralytics settings; avoids relying on a writable user profile.
ULTRALYTICS_CONFIG_DIR = ROOT / ".runtime" / "ultralytics"
# The two independent Webots scenes started only by `run_demo.py --webots`.
# Their matching north-gate geometry represents one monitored area from two sensor viewpoints.
WEBOTS_WORLDS = (
    ROOT / "webots" / "worlds" / "edge1_camera_jetson.wbt",
    ROOT / "webots" / "worlds" / "edge2_vibration_device.wbt",
)


def start(module: str) -> subprocess.Popen[bytes]:
    """Launch one Python module as a child process from the project root."""
    return subprocess.Popen(
        # -u flushes logs immediately, which makes the terminal presentation evidence readable.
        [sys.executable, "-u", "-m", module],
        # A common working directory lets modules find config.py, models, and static files.
        cwd=ROOT,
    )


def wait_for_mqtt(host: str, port: int, timeout: float = 30) -> None:
    """Wait until the embedded MQTT broker accepts a TCP/MQTT connection."""
    # A monotonic clock is unaffected if the Windows clock changes while waiting.
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        # This temporary client is only a readiness probe; it does not subscribe or publish.
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv311)
        try:
            client.connect(host, port, keepalive=5)
            client.disconnect()
            return
        except OSError:
            # The broker process may still be binding its port, so retry shortly.
            time.sleep(0.25)
    raise RuntimeError(f"MQTT broker {host}:{port} did not become ready")


def wait_for_api(path: str, timeout: float = 60) -> dict[str, object]:
    """Poll a Flask API endpoint until it returns a successful JSON response."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            # CLOUD_URL comes from config.py and normally resolves to http://127.0.0.1:8000.
            response = requests.get(f"{CLOUD_URL}{path}", timeout=1)
            if response.ok:
                return response.json()
        except requests.RequestException:
            # Flask or the requested endpoint may not be ready yet; keep polling until timeout.
            pass
        time.sleep(0.4)
    raise RuntimeError(f"Cloud API {path} did not become ready")


def webots_executable() -> Path:
    """Find Webots from an explicit setting, PATH, or standard Windows install locations."""
    # The environment variable is the most reliable option when Webots is installed elsewhere.
    configured = os.getenv("PERIMETER_WEBOTS_EXE") or shutil.which("webots")
    if configured:
        return Path(configured)
    # Fall back to the common Windows Webots installation folder.
    home = Path(os.getenv("ProgramFiles", "C:/Program Files")) / "Webots"
    # R2025a may expose webots.exe directly or below its MSYS installation tree.
    candidates = [home / "webots.exe", *home.glob("msys64/*/bin/webots.exe")]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise RuntimeError("Webots was not found. Set PERIMETER_WEBOTS_EXE to its executable path.")


def main() -> None:
    """Start the selected demo mode, wait for readiness, then clean up all children."""
    # --webots switches from the RGB-only MQTT demo to the two-world Webots demonstration.
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--webots",
        action="store_true",
        help="Run the camera and vibration edge worlds with gateway relays in Webots",
    )
    args = parser.parse_args()
    print("Root is : ", ROOT)
    # Create a project-local Ultralytics settings directory once per machine/run.
    ULTRALYTICS_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    # Do not overwrite an explicit user choice, but provide a safe local default otherwise.
    os.environ.setdefault("YOLO_CONFIG_DIR", str(ULTRALYTICS_CONFIG_DIR))

    # `simulator` is the executable path in Webots mode and None in default MQTT-only mode.
    simulator = webots_executable() if args.webots else None
    # Both modes need the RGB edge and cloud YOLO weights.
    required_files = [EDGE_MODEL_PATH, CLOUD_MODEL_PATH]
    if simulator:
        # Webots mode additionally needs the vibration checkpoint and both .wbt world files.
        required_files.extend((VIBRATION_MODEL_PATH, *WEBOTS_WORLDS))
    # Fail before starting partial services when a required model or world file is missing.
    missing = [str(path.relative_to(ROOT)) for path in required_files if not path.exists()]
    if missing:
        raise RuntimeError(f"Missing required demo files: {', '.join(missing)}")

    # Keep every launched process so the finally block can stop all of them reliably.
    processes: list[subprocess.Popen[bytes]] = []
    try:
        # Start infrastructure first: all other components require the MQTT broker.
        processes.append(start("broker.app"))
        wait_for_mqtt(MQTT_HOST, MQTT_PORT)

        # Start the application server next; it owns APIs, SQLite, dashboard, and cloud inference.
        processes.append(start("cloud.app"))
        wait_for_api("/api/health")

        if simulator:
            # Create fresh ABP session keys for this Webots run only. These values are inherited
            # by the network server and Webots controllers, but are never written to source code.
            # Separate key pairs keep camera and vibration uplinks logically independent.
            os.environ["PERIMETER_NWK_SKEY"] = secrets.token_hex(16)
            os.environ["PERIMETER_APP_SKEY"] = secrets.token_hex(16)
            os.environ["PERIMETER_VIBRATION_NWK_SKEY"] = secrets.token_hex(16)
            os.environ["PERIMETER_VIBRATION_APP_SKEY"] = secrets.token_hex(16)

            # Decode UDP frames from both simulated gateway relays and publish decoded events to MQTT.
            processes.append(start("gateway.network_server"))
            # Webots controllers use Python packages from this virtual environment.
            environment = os.environ.copy()
            environment["PATH"] = str(Path(sys.executable).parent) + os.pathsep + environment["PATH"]
            for index, world in enumerate(WEBOTS_WORLDS):
                # Use different controller ports (1234 and 1235) because both Webots instances run together.
                webots_command = [
                    str(simulator),
                    f"--port={1234 + index}",
                    # Keep Webots process-owned by this launcher while retaining realtime controller behavior.
                    "--batch",
                    "--stdout",
                    "--stderr",
                    "--mode=realtime",
                ]
                # Headless CI/remote desktops can avoid graphics-driver failures while keeping controllers active.
                if os.getenv("PERIMETER_WEBOTS_NO_RENDERING", "").lower() in {"1", "true", "yes"}:
                    webots_command.append("--no-rendering")
                webots_command.append(str(world))
                processes.append(subprocess.Popen(
                    webots_command,
                    cwd=ROOT,
                    env=environment,
                ))
        else:
            # Default mode uses the standalone logical RGB edge instead of Webots controllers.
            processes.append(start("edge.app"))

        # Webots needs longer for two simulators, models, and retained statuses to become ready.
        deadline = time.monotonic() + (150 if simulator else 30)
        while time.monotonic() < deadline:
            # The cloud aggregates retained MQTT status from the camera and vibration edge services.
            status = wait_for_api("/api/status")
            camera_online = (status.get("edge") or {}).get("status") == "online"
            vibration_online = (status.get("vibration_edge") or {}).get("status") == "online"
            # Default mode needs only RGB; Webots mode requires both independent edge worlds.
            if camera_online and (not simulator or vibration_online):
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("YOLO11n edge worker did not come online")

        # Print a concise handoff summary only after every required service is online.
        print("\nRGB object-detection demo is running.")
        print(f"Dashboard:   {CLOUD_URL}")
        print(f"MQTT broker: {MQTT_HOST}:{MQTT_PORT}")
        edge_name = "simulated Jetson Nano in Webots" if simulator else "logical edge"
        print(f"Edge model:  YOLO11n ({edge_name}, executed on laptop CPU)")
        if simulator:
            print("Edge-1 world: Jetson Nano camera profile with YOLO11n")
            print("Edge-2 world: Simple vibration device profile with Tiny 1D CNN")
        print("Cloud model: YOLO11m (laptop CPU)")
        print("Press Ctrl+C here to stop.\n")

        # Keep the launcher alive while every child is alive. poll() returns None for a running process.
        while all(process.poll() is None for process in processes):
            time.sleep(0.5)
        # If a child dies without Ctrl+C, fail clearly so the finally block performs cleanup.
        raise RuntimeError("One of the demo processes stopped unexpectedly")
    except KeyboardInterrupt:
        # Ctrl+C is the normal presentation shutdown path.
        print("\nStopping demo...")
        # Ignore repeated Ctrl+C presses while child process trees are being terminated.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    finally:
        # Stop in reverse startup order: Webots/edge first, then cloud, then broker.
        for process in reversed(processes):
            if process.poll() is None:
                if os.name == "nt":
                    # /T includes controller/child processes; /F prevents stale processes holding demo ports.
                    subprocess.run(
                        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                        check=False,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                else:
                    # Non-Windows platforms receive a normal termination request first.
                    process.terminate()
        # Reap child processes so they do not remain as zombies after the launcher exits.
        for process in processes:
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                # Last-resort cleanup for a process that ignores normal termination.
                process.kill()


if __name__ == "__main__":
    # Run only when this file is executed directly, not when it is imported by a test/tool.
    main()

