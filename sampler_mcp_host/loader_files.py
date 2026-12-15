"""Payload for common.install; this module does not install or launch anything."""
from pathlib import Path


def loader_files():
    folder = Path(__file__).with_name("loader")
    payload = {name: (folder / name).read_bytes() for name in
               ("SamplerBridge.py", "SamplerBridge.qml", "SamplerBridge.svg", "config.json", "startup.py")}
    payload.update({"MCPNext.py": payload["SamplerBridge.py"], "MCPNext.qml": payload["SamplerBridge.qml"],
                    "MCPNext.svg": payload["SamplerBridge.svg"], "bootstrap.py": payload["startup.py"]})
    return payload
