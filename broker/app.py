"""Run the local anonymous MQTT broker used by the demonstration processes."""

from __future__ import annotations

import asyncio  # Runs the asynchronous aMQTT broker lifecycle.

# Broker is the embedded MQTT server; config supplies its shared local bind address.
from amqtt.broker import Broker

from config import MQTT_HOST, MQTT_PORT


# aMQTT configuration for the deliberately local, anonymous demonstration broker.
BROKER_CONFIG = {
    "listeners": {
        "default": {
            "type": "tcp",
            "bind": f"{MQTT_HOST}:{MQTT_PORT}",
        }
    },
    "plugins": {
        "amqtt.plugins.authentication.AnonymousAuthPlugin": {
            "allow_anonymous": True
        },
        "amqtt.plugins.sys.broker.BrokerSysPlugin": {"sys_interval": 10},
    },
}


async def run_broker() -> None:
    """Start the broker and keep it alive until its process is terminated."""
    broker = Broker(BROKER_CONFIG)
    await broker.start()
    print(f"[broker] MQTT 3.1.1 listening on {MQTT_HOST}:{MQTT_PORT}", flush=True)
    # Nothing sets this event in normal operation; the launcher terminates the process at shutdown.
    stop_event = asyncio.Event()
    try:
        await stop_event.wait()
    finally:
        await broker.shutdown()


def main() -> None:
    """Provide a synchronous module entry point for `python -m broker.app`."""
    try:
        asyncio.run(run_broker())
    except KeyboardInterrupt:
        # Lets a developer stop this module directly without a traceback.
        pass


if __name__ == "__main__":
    main()
