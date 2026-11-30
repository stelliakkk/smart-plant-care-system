"""Development broker with per-device authentication and exact-topic ACLs.
Start in backend with python -m scripts.dev_broker.
"""
import argparse
import asyncio
import sys
from pathlib import Path

if not __package__:  # Also support: python scripts/dev_broker.py
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from amqtt.broker import Broker
from app.config import settings
from app.core.access import camera_peer_file

def build_config(host, port):
    return {
        "listeners": {"default": {"type": "tcp", "bind": f"{host}:{port}", "max_connections": 100}},
        "plugins": {"app.mqtt.broker_policy.DeviceAuth": {}, "app.mqtt.broker_policy.DeviceTopics": {}},
    }

async def serve(host, port):
    camera_peer_file().unlink(missing_ok=True)
    broker = Broker(build_config(host, port))
    await broker.start()
    try:
        await asyncio.Event().wait()
    finally:
        await broker.shutdown()
        camera_peer_file().unlink(missing_ok=True)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=settings.mqtt_port)
    args = parser.parse_args()
    try:
        asyncio.run(serve(args.host, args.port))
    except KeyboardInterrupt:
        pass
