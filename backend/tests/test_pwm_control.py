"""PWM协议和权限检查；MQTT全部替身，不操作真实负载。"""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.main import app, _on_status
from app.config import settings
from app.core.access import credentials
from app.db.models import ActuatorCommand, AutomationState
from app.db.session import SessionLocal, init_db
from app.mqtt import topics
from app.mqtt.client import mqtt_client
from app.schemas.device import CommandRequest
from app.services import command_service as cs, device_service as ds, automation_service as auto

NAMES = ('pump', 'fertilizer', 'spray', 'grow_light')
DEFAULTS = dict(pump=50, fertilizer=50, spray=50, grow_light=100)


@pytest.fixture
def ready(monkeypatch):
    init_db()
    with SessionLocal() as db:
        db.execute(delete(ActuatorCommand))
        db.execute(delete(AutomationState))
        db.commit()
    ds._status_cache.clear()
    ds._uptime_seen.clear()
    ds.mark_seen(settings.device_id, uptime_s=100, boot_id='1234abcd', control_ready=True,
        automation_ready=True, timed_pumps_ready=True, automation={name: False for name in NAMES},
        actuators={name: False for name in NAMES}, pwm_ready=True,
        duty_settings=DEFAULTS, duty_outputs={name: 0 for name in NAMES})
    packets = []
    monkeypatch.setattr(mqtt_client, '_connected', True)
    monkeypatch.setattr(mqtt_client, 'publish_json',
        lambda topic, payload, qos=0: packets.append((topic, payload, qos)) or True)
    yield packets
    ds._status_cache.clear()


def operator():
    return TestClient(app, headers={'Authorization': 'Bearer ' + credentials()['operator']})


@pytest.mark.parametrize('name', NAMES)
@pytest.mark.parametrize('duty', [1, 100])
def test_setting_protocol_ack_and_heartbeat(ready, name, duty):
    client = operator()
    with cs.control_lock, SessionLocal() as db:
        row, state = auto._load(db)
        state[auto.MODE_KEYS[name]] = True
        auto._save(db, row, state)
    result = client.post('/api/device/duty', json={'actuator': name, 'duty_percent': duty}).json()
    assert result['sent']
    _, packet, qos = ready[-1]
    assert qos == 1
    assert packet['action'] == 'set_duty' and packet['duty_percent'] == duty
    assert packet['duration_ms'] == 0 and packet['source'] == 'manual'
    assert packet['boot_id'] == '1234abcd' and 114000 <= packet['deadline_uptime_ms'] <= 116000
    assert not auto.status()[auto.MODE_KEYS[name]]
    cs.acknowledge(topics.topic_command_ack(settings.device_id), {
        'command_id': result['command_id'], 'boot_id': '1234abcd', 'actuator': name,
        'result': 'done', 'reason': 'duty_saved'})
    row = next(row for row in cs.history() if row['command_id'] == result['command_id'])
    assert row['duty_percent'] == duty and row['result'] == 'done'
    # ACK不是心跳：不会臆造板端设置，直到新心跳明确报告。
    assert ds.get_status().duty_settings == DEFAULTS
    ds.mark_seen(settings.device_id, pwm_ready=True,
        duty_settings={**DEFAULTS, name: duty}, duty_outputs={name: 0 for name in NAMES})
    assert client.get('/api/device/status').json()['duty_settings'][name] == duty


@pytest.mark.parametrize('duty', [0, -1, 101, True, 50.5, '50', None])
def test_strict_input_rejected_without_publish(ready, duty):
    response = operator().post('/api/device/duty', json={'actuator': 'pump', 'duty_percent': duty})
    assert response.status_code == 422
    assert not ready


def test_roles_and_legacy_firmware(ready):
    request = {'actuator': 'grow_light', 'duty_percent': 25}
    assert TestClient(app).post('/api/device/duty', json=request,
                               headers={'X-Plant-Request': '1'}).status_code == 401
    viewer = TestClient(app, headers={'Authorization': 'Bearer ' + credentials()['viewer']})
    assert viewer.post('/api/device/duty', json=request).status_code == 403
    ds.mark_seen(settings.device_id, pwm_ready=False)
    result = operator().post('/api/device/duty', json=request).json()
    assert not result['sent'] and '固件' in result['reason'] and not ready
    # 不支持调占空比的旧固件，开关兼容性不受影响。
    assert cs.submit(CommandRequest(actuator='grow_light', action='off'))['sent']


def test_boot_and_bad_status_clear_capability(ready):
    ds.mark_seen(settings.device_id, boot_id='deadbeef')
    assert not ds.get_status().pwm_ready and not ds.get_status().duty_settings
    for bad in ({**DEFAULTS, 'pump': True}, {**DEFAULTS, 'pump': 0}, {'pump': 50}):
        ds.mark_seen(settings.device_id, pwm_ready=True, duty_settings=bad,
                     duty_outputs={name: 0 for name in NAMES})
        assert not ds.get_status().pwm_ready
    _on_status(topics.topic_status(settings.device_id), dict(
        device_id=settings.device_id, boot_id='deadbeef', pwm_ready=True,
        duty_settings=DEFAULTS, duty_outputs={name: 0 for name in NAMES}))
    assert ds.get_status().pwm_ready


def test_offline_or_publish_failure_is_not_success(ready, monkeypatch):
    client = operator()
    request = {'actuator': 'spray', 'duty_percent': 65}
    monkeypatch.setattr(mqtt_client, '_connected', False)
    assert not client.post('/api/device/duty', json=request).json()['sent']
    assert not ready
    monkeypatch.setattr(mqtt_client, '_connected', True)
    monkeypatch.setattr(mqtt_client, 'publish_json', lambda *a, **kw: False)
    result = client.post('/api/device/duty', json=request).json()
    assert not result['sent'] and result['record']['result'] == 'failed'
