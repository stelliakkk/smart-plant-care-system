"""Provision per-installation keys and the matching private firmware headers."""
import json
from app.config import BASE_DIR
from app.core.access import credentials

def provision():
    keys = credentials()
    for board, role in (("esp32s3_plant_edge", "edge"), ("esp32cam_vision_edge", "camera")):
        target = BASE_DIR.parent / "edge" / board / "main" / "generated_access.h"
        defines = {"LOCAL_MQTT_PASSWORD": keys[role]}
        if role == "camera":
            defines["LOCAL_CAPTURE_TOKEN"] = keys["capture"]
        content = "#pragma once\n" + "".join(f"#define {k} {json.dumps(v)}\n" for k,v in defines.items())
        if not target.exists() or target.read_text() != content:
            target.write_text(content, encoding="ascii")

if __name__ == "__main__":
    provision()
