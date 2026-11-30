"""Local credentials shared by the launcher, broker and API. Never served as assets."""
import json
import os
import secrets
import tempfile
from functools import lru_cache
from pathlib import Path

from app.config import settings

ROLES = ("operator", "viewer", "backend", "edge", "camera", "simulator", "capture")

@lru_cache
def credentials():
    path = Path(settings.access_file)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name, delete=False) as stream:
            json.dump({role: secrets.token_urlsafe(32) for role in ROLES}, stream, indent=2)
        try:
            # Publish complete contents atomically; retain the first concurrent creator.
            os.link(stream.name, path)
        except FileExistsError:
            pass
        finally:
            os.unlink(stream.name)
    values = json.loads(path.read_text(encoding="utf-8"))
    if any(not isinstance(values.get(role), str) or len(values[role]) < 32 for role in ROLES):
        raise ValueError("Invalid local credential file")
    if len({values[role] for role in ROLES}) != len(ROLES):
        raise ValueError("Each identity needs a distinct credential")
    return values

def camera_peer_file():
    return settings.access_file.with_name("camera-peer.local")
