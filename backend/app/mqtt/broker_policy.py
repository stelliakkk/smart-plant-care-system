"""The device login binds a client ID, a topic role and the discovered CAM peer."""
import hmac
from dataclasses import dataclass
from ipaddress import IPv4Address
from amqtt.contexts import Action
from amqtt.plugins.base import BaseAuthPlugin, BaseTopicPlugin
from app.config import settings
from app.core.access import credentials, camera_peer_file
from app.mqtt import topics


class DeviceAuth(BaseAuthPlugin):
    @dataclass
    class Config:
        pass

    async def authenticate(self, *, session):
        clients = {"backend": settings.mqtt_client_id, "edge": settings.device_id,
                   "camera": settings.camera_device_id, "simulator": "sim-" + settings.device_id}
        role = session.username
        if session.will_flag:
            return False
        if role not in clients or session.client_id != clients[role] or not session.password:
            return False
        if not hmac.compare_digest(session.password.encode(), credentials()[role].encode()):
            return False
        if role == "camera":
            path = camera_peer_file()
            temp = path.with_suffix(".local.tmp")
            temp.write_text(str(IPv4Address(session.remote_address)), encoding="ascii")
            temp.replace(path)
        return True


class DeviceTopics(BaseTopicPlugin):
    @dataclass
    class Config:
        pass

    async def topic_filtering(self, *, session=None, topic=None, action=None):
        if not session:
            return False
        edge = settings.device_id
        status = topics.topic_status(edge)
        telemetry = topics.topic_telemetry(edge)
        ack = topics.topic_command_ack(edge)
        command = topics.topic_command(edge)
        camera = topics.topic_status(settings.camera_device_id)
        simulated = f"plant/{edge}/simulated"
        if action == Action.PUBLISH:
            acl = {"backend": (command,), "camera": (camera,), "edge": (status, telemetry, ack),
                   "simulator": (simulated,)}
        elif action in (Action.SUBSCRIBE, Action.RECEIVE):
            acl = {"backend": (status, telemetry, ack, camera, simulated), "edge": (command,)}
        else:
            return False
        return topic in acl.get(session.username, ())
