"""Timed demo uses isolated storage and mocked MQTT; never real GPIO/AI."""
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
import pytest
from tests.client import operator_client
from app.core.access import credentials
from sqlalchemy import delete
from app.main import app, _on_status
from app.config import settings
from app.db.models import AutomationState, ActuatorCommand
from app.db.session import SessionLocal, init_db
from app.mqtt.client import mqtt_client
from app.mqtt import topics
from app.schemas.device import CommandRequest
from app.services import automation_service as auto, command_service as cs, device_service as ds

@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    init_db()
    with SessionLocal() as db:
        db.execute(delete(AutomationState));db.execute(delete(ActuatorCommand));db.commit()
    ds._status_cache.clear()
    ds.mark_seen(settings.device_id,uptime_s=100,boot_id='1234abcd',control_ready=True,
        automation_ready=True,timed_pumps_ready=True,
        automation={n:False for n in ('pump','fertilizer','spray','grow_light')},
        actuators={n:False for n in ('pump','fertilizer','spray','grow_light')})
    packets=[]
    monkeypatch.setattr(mqtt_client,'_connected',True)
    monkeypatch.setattr(mqtt_client,'publish_json',lambda topic,payload,qos=0:packets.append(payload) or True)
    yield packets
    ds._status_cache.clear()

def due(name='pump', **values):
    with cs.control_lock,SessionLocal() as db:
        row,state=auto._load(db);state[auto.MODE_KEYS[name]]=True
        state['pump_schedules'][name].update(interval_sec=60,duration_ms=1000,
            next_run=(datetime.now()-timedelta(seconds=1)).isoformat())
        state['pump_schedules'][name].update(values)
        auto._save(db,row,state)
    ds.get_status().automation[name]=True

def ack(packet,result='done',reason='test'):
    cs.acknowledge(topics.topic_command_ack(settings.device_id),dict(
        command_id=packet['command_id'],boot_id='1234abcd',actuator=packet['actuator'],result=result,reason=reason))

@pytest.fixture
def ai_clock(monkeypatch):
    class Clock(datetime):
        current = datetime.now()

        @classmethod
        def now(cls):
            return cls.current

    monkeypatch.setattr(auto, 'datetime', Clock)
    monkeypatch.setattr(settings, 'vision_interval_sec', 300)
    return Clock

def ai_photo(clock, photo_id, *, water='normal', nutrient='normal', source='scheduled', status='done'):
    clock.current += timedelta(minutes=5)
    auto.evaluate(dict(id=photo_id, ts=clock.now(), source=source, status=status,
                       result=dict(water_status=water, nutrient_status=nutrient)))

def enable_hybrid(clock):
    ds.get_status().automation['pump'] = True
    state = auto.set_pump_mode('pump', 'hybrid')
    due_at = datetime.fromisoformat(state['pump_schedules']['pump']['next_run'])
    assert due_at == clock.now() + timedelta(hours=24)
    return due_at

def test_hybrid_waits_for_completion_and_fresh_dry_pair(isolated, ai_clock):
    auto.configure_pump('pump', 60, 2400)
    due_at = enable_hybrid(ai_clock)
    ai_photo(ai_clock, 1, water='dry_signs')
    auto.pump_tick()
    assert not isolated
    ai_clock.current = due_at
    auto.pump_tick()
    auto.pump_tick()
    assert [(p['actuator'],p['duration_ms']) for p in isolated] == [('pump', 2400)]
    ack(isolated[0], 'running')
    ai_photo(ai_clock, 2, water='dry_signs')
    assert not auto.status()['pump_schedules']['pump']['hybrid_observe_after']
    ack(isolated[0], 'done', reason='duration_elapsed')
    completed = ai_clock.now()
    ai_clock.current = completed + timedelta(minutes=30, seconds=30)
    auto.evaluate(dict(id=3, ts=completed + timedelta(minutes=29), source='scheduled', status='done',
                       result=dict(water_status='dry_signs')))
    assert auto.status()['pump_schedules']['pump']['ai_count'] == 0
    ai_photo(ai_clock, 4, water='dry_signs', source='manual')
    assert auto.status()['pump_schedules']['pump']['ai_count'] == 1
    ai_photo(ai_clock, 5, water='dry_signs')
    assert [(p['actuator'],p['duration_ms']) for p in isolated] == [('pump', 2400), ('pump', 3000)]
    ack(isolated[-1], 'done', reason='duration_elapsed')
    for i in (6, 7):
        ai_photo(ai_clock, i, water='dry_signs')
    assert len(isolated) == 2

def test_hybrid_keeps_24_hour_limit_and_base_phase_across_restart(isolated, ai_clock):
    due_at = enable_hybrid(ai_clock)
    ai_clock.current = due_at
    auto.pump_tick()
    ack(isolated[-1], 'done', reason='duration_elapsed')
    ai_clock.current += timedelta(hours=2)
    ai_photo(ai_clock, 1, water='dry_signs')
    ai_photo(ai_clock, 2, water='dry_signs')
    ack(isolated[-1], 'done', reason='duration_elapsed')
    assert len(isolated) == 2
    before = auto.status()['pump_schedules']['pump']
    auto.reset_sequence()
    after = auto.status()['pump_schedules']['pump']
    assert after['next_run'] == before['next_run']
    assert after['hybrid_add_until'] == before['hybrid_add_until']
    ai_clock.current = due_at + timedelta(hours=24)
    auto.pump_tick()
    assert len(isolated) == 3
    ack(isolated[-1], 'done', reason='duration_elapsed')
    ai_clock.current += timedelta(minutes=30)
    ai_photo(ai_clock, 3, water='dry_signs')
    ai_photo(ai_clock, 4, water='dry_signs')
    assert len(isolated) == 3
    ai_clock.current = datetime.fromisoformat(before['hybrid_add_until'])
    ai_photo(ai_clock, 5, water='dry_signs')
    ai_photo(ai_clock, 6, water='dry_signs')
    assert len(isolated) == 4

@pytest.mark.parametrize('outcome', ['rejected', 'stopped', 'offline'])
def test_hybrid_skipped_or_incomplete_base_never_adds(isolated, ai_clock, outcome):
    ai_clock.current = enable_hybrid(ai_clock)
    if outcome == 'offline':
        ds.get_status().online = False
    auto.pump_tick()
    if outcome != 'offline':
        ack(isolated[-1], 'rejected' if outcome == 'rejected' else 'done', reason='mqtt_disconnected')
    else:
        ds.get_status().online = True
    before = len(isolated)
    ai_clock.current += timedelta(hours=1)
    ai_photo(ai_clock, 1, water='dry_signs')
    ai_photo(ai_clock, 2, water='dry_signs')
    assert len(isolated) == before
    assert not auto.status()['pump_schedules']['pump']['hybrid_observe_after']

def test_hybrid_does_not_stack_with_imminent_base_or_replay_downtime(isolated, ai_clock):
    due_at = enable_hybrid(ai_clock)
    ai_clock.current = due_at
    auto.pump_tick()
    ack(isolated[-1], 'done', reason='duration_elapsed')
    ai_clock.current = due_at + timedelta(hours=24) - timedelta(minutes=35)
    ai_photo(ai_clock, 1, water='dry_signs')
    ai_photo(ai_clock, 2, water='dry_signs')
    assert len(isolated) == 1
    ai_clock.current = due_at + timedelta(days=2, hours=1)
    auto.reset_sequence()
    auto.pump_tick()
    assert len(isolated) == 1
    assert auto.status()['pump_schedules']['pump']['next_run'] == (due_at+timedelta(days=3)).isoformat()

def test_hybrid_api_water_only_and_legacy_modes_still_available(isolated, ai_clock):
    client = operator_client(app)
    path = '/api/device/pump-mode'
    assert client.post(path, json={'actuator': 'fertilizer', 'mode': 'hybrid'}).status_code == 400
    for mode in ('off', 'ai', 'hybrid', 'off'):
        response = client.post(path, json={'actuator': 'pump', 'mode': mode})
        assert response.status_code == 200 and response.json()['pump_modes']['pump'] == mode
        assert response.json()['pump_modes']['fertilizer'] == 'off'

@pytest.mark.parametrize(('actuator', 'fields'), [
    ('pump', {'water': 'dry_signs'}),
    ('fertilizer', {'nutrient': 'deficiency_signs'}),
])
def test_manual_ai_pair_runs_one_limited_command_and_keeps_cooldown(isolated, ai_clock, monkeypatch, actuator, fields):
    monkeypatch.setattr(settings, 'vision_interval_sec', 0)
    ds.get_status().automation[actuator] = True
    auto.set_pump_mode(actuator, 'ai')
    ai_photo(ai_clock, 1, source='manual', **fields)
    assert auto.status()['pump_schedules'][actuator]['ai_count'] == 1
    auto.pump_tick()
    assert not isolated
    ai_photo(ai_clock, 2, source='manual', **fields)
    assert [(p['actuator'], p['duration_ms'], p['source']) for p in isolated] == [(actuator, 3000, 'auto')]
    ack(isolated[0], 'running')
    ack(isolated[0], 'done')
    schedule = auto.status()['pump_schedules'][actuator]
    assert schedule['last_command_status']['result'] == 'done'
    assert schedule['next_run'] == ''
    auto.reset_sequence()
    assert auto.status()['pump_schedules'][actuator]['ai_cooldown_until'] == schedule['ai_cooldown_until']
    ai_photo(ai_clock, 3, **fields)
    ai_photo(ai_clock, 4, **fields)
    assert len(isolated) == 1

def test_ai_simultaneous_priority_consumes_fertilizer_pair(isolated, ai_clock):
    for name in auto.PUMPS:
        ds.get_status().automation[name] = True
        auto.set_pump_mode(name, 'ai')
    for i in (1, 2):
        ai_photo(ai_clock, i, water='dry_signs', nutrient='deficiency_signs')
    assert [p['actuator'] for p in isolated] == ['pump']
    schedule = auto.status()['pump_schedules']['fertilizer']
    assert schedule['ai_count'] == 0
    assert '补水优先' in schedule['last_reason']
    ack(isolated[0], 'done')
    ai_photo(ai_clock, 3, nutrient='deficiency_signs')
    assert len(isolated) == 1
    ai_photo(ai_clock, 4, nutrient='deficiency_signs')
    assert [p['actuator'] for p in isolated] == ['pump', 'fertilizer']

def test_fertilizer_resets_on_overwater_and_skips_failure(isolated, ai_clock):
    ds.get_status().automation['fertilizer'] = True
    auto.set_pump_mode('fertilizer', 'ai')
    ai_photo(ai_clock, 1, nutrient='deficiency_signs', source='manual')
    assert auto.status()['pump_schedules']['fertilizer']['ai_count'] == 1
    ai_photo(ai_clock, 2, water='excess_signs', nutrient='deficiency_signs')
    assert auto.status()['pump_schedules']['fertilizer']['ai_count'] == 0
    ai_photo(ai_clock, 4, nutrient='deficiency_signs')
    ai_photo(ai_clock, 5, status='error')
    assert auto.status()['pump_schedules']['fertilizer']['ai_count'] == 1
    ai_photo(ai_clock, 6, water='excess_signs', nutrient='deficiency_signs')
    assert auto.status()['pump_schedules']['fertilizer']['ai_count'] == 0
    assert not isolated


@pytest.mark.parametrize(('actuator', 'fields', 'duration'), [
    ('pump', {'water_status': 'dry_signs'}, 3000),
    ('fertilizer', {'nutrient_status': 'deficiency_signs'}, 3000),
    ('spray', {'pest_status': 'detected', 'pest_evidence': '多片叶有啃食孔'}, 2000),
])
@pytest.mark.parametrize('gap_sec', [600, 601])
def test_ai_pair_skips_failed_photo_within_ten_minutes(isolated, ai_clock, actuator, fields, duration, gap_sec):
    ds.get_status().automation[actuator] = True
    if actuator == 'spray':
        auto.configure(actuator, True)
    else:
        auto.set_pump_mode(actuator, 'ai')
    first = ai_clock.now() + timedelta(seconds=1)
    ai_clock.current = first
    auto.evaluate(dict(id=1, ts=first, source='manual', status='done', result=fields))
    ai_clock.current = first + timedelta(minutes=5)
    auto.evaluate(dict(id=2, ts=ai_clock.now(), source='scheduled', status='error'))
    state = auto.status()
    count = state['count'] if actuator == 'spray' else state['pump_schedules'][actuator]['ai_count']
    assert count == 1 and not isolated
    ai_clock.current = first + timedelta(seconds=gap_sec)
    auto.evaluate(dict(id=3, ts=ai_clock.now(), source='manual', status='done', result=fields))
    if gap_sec == 600:
        assert [(packet['actuator'], packet['duration_ms']) for packet in isolated] == [(actuator, duration)]
    else:
        state = auto.status()
        count = state['count'] if actuator == 'spray' else state['pump_schedules'][actuator]['ai_count']
        assert count == 1 and not isolated


@pytest.mark.parametrize(('actuator', 'water', 'nutrient'), [
    ('pump', 'dry_signs', 'normal'), ('fertilizer', 'unknown', 'deficiency_signs'),
])
def test_operator_clears_only_selected_pump_cooldown(isolated, ai_clock, actuator, water, nutrient):
    ds.get_status().automation[actuator] = True
    auto.set_pump_mode(actuator, 'ai')
    for photo_id in (1, 2):
        ai_photo(ai_clock, photo_id, water=water, nutrient=nutrient)
    assert [packet['actuator'] for packet in isolated] == [actuator]
    other = 'fertilizer' if actuator == 'pump' else 'pump'
    until = (ai_clock.now() + timedelta(hours=2)).isoformat()
    with cs.control_lock, SessionLocal() as db:
        row, state = auto._load(db)
        state['cooldown_until'] = until
        state['pump_schedules'][other]['ai_cooldown_until'] = until
        state['pump_schedules']['pump']['hybrid_add_until'] = until
        auto._save(db, row, state)
    path = f'/api/device/automation/reset-pump-cooldown/{actuator}'
    client = operator_client(app)
    viewer = {'Authorization': 'Bearer ' + credentials()['viewer']}
    assert client.post(path, headers=viewer).status_code == 403
    assert client.post(path).status_code == 409
    ack(isolated[0], 'running')
    assert client.post(path).status_code == 409
    ack(isolated[0], 'done')
    ds.get_status().actuators[actuator] = True
    assert client.post(path).status_code == 409
    ds.get_status().actuators[actuator] = False
    response = client.post(path)
    assert response.status_code == 200
    state = response.json()
    assert state['pump_modes'][actuator] == 'ai'
    assert state['pump_schedules'][actuator]['ai_cooldown_until'] == ''
    assert state['pump_schedules'][other]['ai_cooldown_until'] == state['cooldown_until'] == until
    assert state['pump_schedules']['pump']['hybrid_add_until'] == until
    assert len(isolated) == 1
    ai_photo(ai_clock, 3, water=water, nutrient=nutrient, source='manual')
    assert auto.status()['pump_schedules'][actuator]['ai_count'] == 1 and len(isolated) == 1

def test_pump_mode_switch_disables_other_trigger_and_manual_pauses(isolated, ai_clock):
    ds.get_status().automation['pump'] = True
    due('pump')
    auto.set_pump_mode('pump', 'ai')
    auto.pump_tick()
    assert not isolated and auto.status()['pump_modes']['pump'] == 'ai'
    ai_photo(ai_clock, 1, water='dry_signs')
    auto.pause_manual('pump')
    ai_photo(ai_clock, 2, water='dry_signs')
    assert auto.status()['pump_modes']['pump'] == 'off'
    assert not isolated
    auto.set_pump_mode('pump', 'timed')
    ai_photo(ai_clock, 3, water='dry_signs')
    ai_photo(ai_clock, 4, water='dry_signs')
    assert not isolated
    auto.pump_tick()
    assert [p['duration_ms'] for p in isolated] == [1000]

def test_defaults_disabled_and_unconfigured(isolated):
    state=auto.status()
    assert not state['pump_auto'] and not state['fertilizer_auto']
    with pytest.raises(ValueError):auto.configure('pump',True)
    auto.pump_tick();assert not isolated

def test_configure_pauses_and_resume_waits_full_interval(isolated):
    auto.configure_pump('pump',60,1000);auto.configure('pump',True)
    state=auto.status()
    assert state['pump_auto'] and datetime.fromisoformat(state['pump_schedules']['pump']['next_run'])>datetime.now()+timedelta(seconds=55)
    auto.pump_tick();assert not any(p['action']=='on' for p in isolated)
    auto.configure_pump('pump',120,2000)
    assert not auto.status()['pump_auto'] and not auto.status()['pump_schedules']['pump']['next_run']

@pytest.mark.parametrize('name',['pump','fertilizer'])
def test_due_runs_once_and_records_receipt(isolated,name):
    due(name);auto.pump_tick();auto.pump_tick()
    assert len(isolated)==1 and isolated[0]['source']=='auto' and isolated[0]['actuator']==name
    assert isolated[0]['duration_ms']==1000
    ack(isolated[0],'running');ack(isolated[0],'done')
    schedule=auto.status()['pump_schedules'][name]
    assert schedule['last_command_status']['result']=='done'
    assert datetime.fromisoformat(schedule['next_run'])>datetime.now()+timedelta(seconds=55)

def test_two_due_pumps_never_publish_two_on_commands(isolated):
    due('pump');due('fertilizer');auto.pump_tick()
    assert len(isolated)==1 and isolated[0]['actuator']=='pump'
    assert '互斥' in auto.status()['pump_schedules']['fertilizer']['last_reason']

def test_equal_intervals_alternate_over_many_cycles(isolated, monkeypatch):
    """Advance a simulated clock; equal schedules must not starve fertilizer."""
    class Clock(datetime):
        current = datetime.now()

        @classmethod
        def now(cls):
            return cls.current

    monkeypatch.setattr(auto, 'datetime', Clock)
    first_run = Clock.current + timedelta(seconds=60)
    for name in auto.PUMPS:
        due(name, next_run=first_run.isoformat())
    winners=[]
    for cycle in range(40):
        Clock.current = first_run + timedelta(seconds=60*cycle)
        before=len(isolated)
        auto.pump_tick()
        assert len(isolated)==before+1  # Pending command locks out the other pump.
        packet=isolated[-1]
        winners.append(packet['actuator'])
        ack(packet,'running')
        ack(packet,'done')
        auto.pump_tick()  # Repeated tick must not replay the skipped opportunity.
        assert len(isolated)==before+1
    assert winners==['pump','fertilizer']*20

def test_pump_turn_survives_restart_and_single_due_pump_can_run(isolated):
    due('pump');due('fertilizer');auto.pump_tick();ack(isolated[-1])
    auto.reset_sequence()
    assert auto.status()['last_scheduled_pump']=='pump'
    due('pump');due('fertilizer');auto.pump_tick()
    assert isolated[-1]['actuator']=='fertilizer'
    ack(isolated[-1])
    # The preferred pump is not due; the other must still run without waiting.
    due('fertilizer');auto.pump_tick()
    assert isolated[-1]['actuator']=='fertilizer' and len(isolated)==3

def test_manual_running_interlocks_timer_and_manual_other(isolated):
    cmd=cs.submit(CommandRequest(actuator='fertilizer',action='on',duration_ms=1000))
    assert cmd['sent']
    due('pump');auto.pump_tick()
    assert len(isolated)==1
    assert not cs.submit(CommandRequest(actuator='pump',action='on',duration_ms=1000))['sent']
    # An OFF command must always bypass the interlock.
    assert cs.submit(CommandRequest(actuator='pump',action='off'))['sent']

def test_board_running_or_unknown_other_prevents_start(isolated):
    due();ds.get_status().actuators['fertilizer']=True;auto.pump_tick();assert not isolated
    due();ds.get_status().actuators.pop('fertilizer');auto.pump_tick();assert not isolated

def test_offline_skips_and_does_not_catch_up(isolated):
    due();ds.get_status().last_seen=datetime.now()-timedelta(seconds=40)
    auto.pump_tick();assert not isolated
    assert '离线' in auto.status()['pump_schedules']['pump']['last_reason']
    ds.mark_seen(settings.device_id);auto.pump_tick();assert not isolated

def test_old_firmware_cannot_receive_new_mode_or_auto_command(isolated):
    due();ds.get_status().timed_pumps_ready=False
    auto.reconcile();auto.pump_tick()
    assert not isolated
    assert not cs.submit(CommandRequest(actuator='pump',action='auto_on'),internal=True)['sent']

def test_manual_operation_pauses_only_corresponding_timer(isolated):
    due('pump');due('fertilizer')
    cs.submit(CommandRequest(actuator='pump',action='off'))
    state=auto.status();assert not state['pump_auto'] and state['fertilizer_auto']
    assert state['pump_schedules']['pump']['next_run']==''

def test_restart_keeps_settings_and_modes_rebases_due_time(isolated):
    due('pump');due('fertilizer');auto.reset_sequence()
    state=auto.status()
    assert state['pump_auto'] and state['fertilizer_auto']
    assert state['pump_schedules']['pump']['interval_sec']==60
    auto.pump_tick();assert not isolated

def test_device_restart_rebases_schedule(isolated):
    due()
    _on_status('plant/edge01/status',dict(device_id=settings.device_id,boot_id='87654321',uptime_s=1,
        control_ready=True,automation_ready=True,timed_pumps_ready=True,
        automation={'pump':True,'fertilizer':False,'spray':False,'grow_light':False},
        actuators={'pump':False,'fertilizer':False,'spray':False,'grow_light':False}))
    auto.pump_tick();assert not any(p['action']=='on' for p in isolated)

def test_publish_failure_consumes_occurrence_and_never_retries(isolated,monkeypatch):
    due();calls=[]
    monkeypatch.setattr(mqtt_client,'publish_json',lambda *a,**k:calls.append(a) or False)
    auto.pump_tick();auto.pump_tick()
    assert len(calls)==1 and auto.status()['pump_schedules']['pump']['last_command_status']['result']=='failed'

def test_unknown_receipt_and_duplicate_ticks_do_not_repeat(isolated):
    due()
    with ThreadPoolExecutor(max_workers=4) as pool:list(pool.map(lambda _:auto.pump_tick(),range(4)))
    assert len(isolated)==1
    with SessionLocal() as db:
        row=db.get(ActuatorCommand,isolated[0]['command_id']);row.updated_at=datetime.now()-timedelta(seconds=20);db.commit()
    assert cs.history()[0]['result']=='timeout'
    auto.pump_tick();assert len(isolated)==1

@pytest.mark.parametrize('bad',[dict(interval_sec=0),dict(interval_sec=604801),dict(duration_ms=0),dict(duration_ms=30001),dict(interval_sec=True),dict(duration_ms=1.5)])
def test_api_rejects_invalid_schedule(isolated,bad):
    with operator_client(app) as client:
        body=dict(actuator='pump',interval_sec=60,duration_ms=1000);body.update(bad)
        assert client.post('/api/device/pump-schedule',json=body).status_code==422

def test_api_and_stop_all_pause_four_modes(isolated):
    with operator_client(app) as client:
        assert client.post('/api/device/automation',json=dict(actuator='pump',enabled=True)).status_code==400
        assert client.post('/api/device/pump-schedule',json=dict(actuator='pump',interval_sec=120,duration_ms=2000)).status_code==200
        assert client.post('/api/device/automation',json=dict(actuator='pump',enabled=True)).status_code==200
        due('fertilizer')
        client.post('/api/device/emergency-stop')
        state=client.get('/api/device/automation').json()
        assert all(not state[k] for k in auto.MODE_KEYS.values())

def test_status_boot_update_waits_for_command_lock(isolated):
    import threading
    started=threading.Event()
    due()
    data=dict(device_id=settings.device_id,boot_id='87654321',uptime_s=1,
        control_ready=True,automation_ready=True,timed_pumps_ready=True,
        automation={'pump':True,'fertilizer':False,'spray':False,'grow_light':False},
        actuators={'pump':False,'fertilizer':False,'spray':False,'grow_light':False})
    def update():
        started.set();_on_status('plant/edge01/status',data)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with cs.control_lock:
            future=pool.submit(update);assert started.wait(1)
            assert ds.get_status().boot_id=='1234abcd'
        future.result(timeout=3)
    auto.pump_tick();assert not any(p['action']=='on' for p in isolated)

def test_completed_manual_command_releases_interlock(isolated):
    cmd=cs.submit(CommandRequest(actuator='fertilizer',action='on',duration_ms=1000))
    assert cmd['sent'];ack(isolated[0],'running');ack(isolated[0],'done')
    due();auto.pump_tick()
    assert len(isolated)==2 and isolated[1]['actuator']=='pump'
