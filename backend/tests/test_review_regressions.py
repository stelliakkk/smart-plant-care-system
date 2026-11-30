"""Regression coverage for the November device and access-control review."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from amqtt.contexts import Action
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.websockets import WebSocketDisconnect

from app.config import settings
from app.core.access import credentials
from app.db import session
from app.db.models import AutomationState, VisionRecord, VisionSequence
from app.main import app, _on_status
from app.mqtt.broker_policy import DeviceAuth, DeviceTopics
from app.mqtt.client import MqttClient
from app.services import camera_service, device_service, vision_service, automation_service
from tests.client import operator_client


def test_photo_and_command_access_and_viewer_logout():
    with TestClient(app) as client:
        assert client.get("/images/test.jpg").status_code == 401
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws"):
                pass
        client.headers["X-Plant-Request"] = "1"
        assert client.post("/api/session", json={"token": credentials()["viewer"]}).is_success
        assert client.get("/api/session").json()["role"] == "viewer"
        assert client.post("/api/device/emergency-stop").status_code == 403
        assert client.delete("/api/session").is_success
        assert client.get("/api/session").status_code == 401


def test_operator_cookie_requires_write_header():
    with TestClient(app) as client:
        assert client.post("/api/session", headers={"X-Plant-Request":"1"},
                           json={"token":credentials()["operator"]}).is_success
        assert client.post("/api/device/emergency-stop").status_code == 403
        assert client.get("/api/health").headers["cache-control"] == "private, no-store"


def test_photo_routes_serve_only_photos(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "image_storage_dir", str(tmp_path))
    (tmp_path / "photo.jpg").write_bytes(b"test-photo")
    (tmp_path / "private.json").write_text("fixture")
    with TestClient(app, headers={"Authorization": "Bearer " + credentials()["viewer"]}) as client:
        assert client.get("/images/photo.jpg").content == b"test-photo"
        assert client.get("/images/private.json").status_code == 404


def test_camera_bound_to_current_peer_and_topic():
    camera_service.update_from_status({"device_id":"cam01","snapshot_url":"http://192.168.4.20/capture"})
    assert camera_service.endpoint().snapshot_url
    _on_status("plant/edge01/status", {"device_id":"cam01","snapshot_url":""})
    assert camera_service.endpoint().snapshot_url
    for url in ("http://192.168.4.21/capture","http://192.168.4.20:8080/capture","http://camera/capture"):
        camera_service.update_from_status({"device_id":"cam01","snapshot_url":url})
        assert not camera_service.endpoint().snapshot_url


def test_broker_roles_and_authenticated_camera_peer():
    camera = SimpleNamespace(username="camera", client_id=settings.camera_device_id,
                             password=credentials()["camera"], remote_address="192.168.4.20", will_flag=False)
    auth = DeviceAuth(SimpleNamespace(config=DeviceAuth.Config()))
    topics = DeviceTopics(SimpleNamespace(config=DeviceTopics.Config()))
    assert asyncio.run(auth.authenticate(session=camera))
    assert asyncio.run(topics.topic_filtering(session=camera,topic="plant/cam01/status",action=Action.PUBLISH))
    assert not asyncio.run(topics.topic_filtering(session=camera,topic="plant/edge01/cmd",action=Action.PUBLISH))
    assert not asyncio.run(topics.topic_filtering(session=camera,topic="plant/#",action=Action.SUBSCRIBE))
    camera.client_id = settings.device_id
    assert not asyncio.run(auth.authenticate(session=camera))


def test_ack_qos_survives_registration_and_reconnect():
    client = MqttClient()
    client._client = Mock()
    client._client.subscribe.return_value = (0, 1)
    handler = Mock()
    topic = "plant/edge01/cmd_ack"
    client.subscribe(topic,handler,qos=1)
    client._on_connect(client._client,None,None,0)
    client.subscribe(topic,handler,qos=1)
    client._resubscribe()
    assert len(client._handlers[topic]) == 1
    assert len(client._client.subscribe.call_args_list) == 3
    assert all(c.kwargs == {"qos":1} for c in client._client.subscribe.call_args_list)


def test_fault_persists_until_explicit_healthy_heartbeat():
    dev = "test-fault"
    device_service.mark_seen(dev, fault="sensor")
    assert device_service.mark_seen(dev).fault == "sensor"
    assert device_service.mark_seen(dev, fault="").fault == ""


def test_history_bounds_and_cursor():
    with operator_client(app) as client:
        dev = "review-history"
        for i in range(3):
            assert client.post("/api/telemetry/simulate",json={"device_id":dev,"light_lux":i}).is_success
        for limit in (0,-1,1001):
            assert client.get("/api/telemetry/history",params={"limit":limit}).status_code == 422
        params = {"device_id":dev,"limit":2}
        page = client.get("/api/telemetry/history",params=params).json()
        assert [r["light_lux"] for r in page["data"]] == [1,2]
        next_page = client.get("/api/telemetry/history",params={**params,"before_id":page["next_cursor"]}).json()
        assert [r["light_lux"] for r in next_page["data"]] == [0]


def test_photo_ids_survive_old_database_cleanup(tmp_path,monkeypatch):
    db_engine = create_engine("sqlite:///" + (tmp_path/"review.db").as_posix())
    sessions = sessionmaker(db_engine, expire_on_commit=False)
    monkeypatch.setattr(session, "engine", db_engine)
    for module in (vision_service, automation_service):
        monkeypatch.setattr(module, "SessionLocal", sessions)
    session.init_db()
    with sessions.begin() as db:
        # Model an existing installation without the new sequence row.
        db.delete(db.get(VisionSequence,"photos"))
        db.add(VisionRecord(id=3, device_id=settings.camera_device_id, ts=datetime.now()-timedelta(days=10)))
        db.add(AutomationState(device_id=settings.device_id,data='{"last_record": 3}'))
    session.init_db()
    vision_service.cleanup()
    monkeypatch.setattr(vision_service,"capture_image",Mock(side_effect=RuntimeError("mock offline")))
    photo = vision_service.run_once()
    assert photo["id"] == 4
    with sessions() as db:
        _, policy = automation_service._load(db)
        assert policy["last_record"] == 4
    db_engine.dispose()
