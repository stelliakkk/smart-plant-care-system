"""Correlated MQTT commands, acknowledgements and honest execution status."""
import threading
import uuid
from datetime import datetime, timedelta
from sqlalchemy import select
from app.config import settings
from app.db.models import ActuatorCommand
from app.db.session import SessionLocal
from app.mqtt import topics
from app.mqtt.client import mqtt_client
from app.services import device_service

control_lock = threading.RLock()
TERMINAL = {'done','rejected','failed','timeout'}

def serialize(row):
    return {key:getattr(row,key) for key in ('command_id','device_id','ts','updated_at','actuator','action','duration_ms','duty_percent','result','reason')}

def _expire(db):
    now = datetime.now()
    expired_sprays=[]
    for row in db.scalars(select(ActuatorCommand).where(ActuatorCommand.result.in_(['pending','running']))):
        status = device_service.get_status(row.device_id)
        if not status.online or status.boot_id != row.boot_id:
            row.result='timeout'; row.reason='设备离线或已重启，旧指令实际状态未知'
            if row.actuator=='spray' and row.action=='on': expired_sprays.append((row.command_id,row.reason))
            continue
        wait = 15 if row.result == 'pending' else row.duration_ms / 1000 + 15
        if row.result == 'running' and row.duration_ms == 0:
            # Continuous light output has no completion deadline; status checks remain available.
            continue
        if (now-row.updated_at).total_seconds() > wait:
            row.result='timeout'
            row.reason='未收到板子确认，实际输出状态未知，请检查设备或发送关闭指令'
            if row.actuator=='spray' and row.action=='on': expired_sprays.append((row.command_id,row.reason))
    db.commit()
    from app.services import automation_service
    for command_id,reason in expired_sprays: automation_service.spray_ack(command_id,'timeout',reason)

def stop_all():
    from app.schemas.device import CommandRequest
    with control_lock:
        results = [submit(CommandRequest(actuator=name, action="off"))
                   for name in ("pump", "fertilizer", "spray", "grow_light")]
    return {"sent": all(item["sent"] for item in results), "commands": results}

def submit(cmd, device_id=None, *, internal=False):
    with control_lock:
        return _submit(cmd, device_id, internal=internal)

def _submit(cmd, device_id=None, *, internal=False):
    from app.services import automation_service as auto
    if not internal and cmd.source == "manual" and cmd.action in ("on","off") and (device_id is None or device_id == settings.device_id):
        auto.pause_manual(cmd.actuator.value)
    device_id = device_id or settings.device_id
    status = device_service.get_status(device_id)
    reason = ''
    if device_id != settings.device_id: reason='只允许控制配置的 S3 设备'
    elif cmd.source != 'manual' and not internal: reason='自动指令仅允许由后端规则生成'
    elif cmd.action in ('auto_on','auto_off') and not internal: reason='请使用自动模式接口'
    elif cmd.action == "light_delays" and status.light_delays is None: reason="请先烧录支持补光延时设置的 S3 固件"
    elif cmd.action == "set_duty" and not status.pwm_ready: reason="请先烧录支持网页PWM设置的新版S3固件"
    elif internal and not status.automation_ready: reason='请先更新 S3 自动控制固件'
    elif not status.online or not mqtt_client.connected: reason='S3 或 MQTT 离线'
    elif not status.control_ready or not status.boot_id: reason='当前 S3 固件未启用网页控制，请先烧录新版固件'
    elif cmd.action == 'on' and cmd.actuator.value != 'grow_light' and not 1 <= cmd.duration_ms <= 30000:
        reason='泵运行时长必须为 1～30000 毫秒'
    if not reason and cmd.actuator.value in auto.PUMPS:
        if internal and not status.timed_pumps_ready:
            reason='请先烧录支持定时泵的新版S3固件'
        elif cmd.action=='on':
            other='fertilizer' if cmd.actuator.value=='pump' else 'pump'
            if status.actuators.get(other) is not False:
                reason='另一泵正在运行或状态未知，补水与施肥互斥'
            else:
                with SessionLocal() as db:
                    _expire(db)
                    active=db.scalar(select(ActuatorCommand).where(
                        ActuatorCommand.device_id==device_id,ActuatorCommand.boot_id==status.boot_id,
                        ActuatorCommand.actuator.in_(auto.PUMPS),ActuatorCommand.action=='on',
                        ActuatorCommand.result.in_(['pending','running'])))
                    if active: reason='补水或施肥指令仍待确认/运行，两泵互斥'
    if not reason and internal and cmd.source != 'manual':
        policy=auto.status()
        name=cmd.actuator.value
        if name=='spray' and cmd.source == 'auto':
            allowed=(cmd.action=='on' and cmd.duration_ms==2000 and policy['spray_auto'] and
                     status.automation.get('spray') and policy['cooldown_remaining_sec']==0 and
                     status.actuators.get('spray') is False)
        elif name in auto.PUMPS:
            schedule = policy['pump_schedules'][name]
            mode = policy['pump_modes'][name]
            if cmd.source == 'ai':
                until = schedule['ai_cooldown_until']
                ai_allowed = (mode == 'ai' and (not until or datetime.now() >= datetime.fromisoformat(until)))
                if mode == 'hybrid':
                    ai_allowed = not auto.hybrid_add_block(schedule)
                mode_allowed = ai_allowed and cmd.duration_ms == auto.AI_PUMP_DURATION_MS
            else:
                mode_allowed = ((mode == 'timed' and cmd.duration_ms == schedule['duration_ms']) or
                                (mode == 'hybrid' and cmd.duration_ms == auto.hybrid_base_duration(schedule)))
            allowed=(cmd.action=='on' and policy[auto.MODE_KEYS[name]] and status.timed_pumps_ready and
                     status.automation.get(name) and status.actuators.get(name) is False and mode_allowed)
        else: allowed=False
        if not allowed: reason='自动模式、时长、冷却或输出状态不满足条件'
    if reason: return dict(sent=False,reason=reason,command=cmd.model_dump(mode='json'),device_id=device_id)
    if cmd.action == 'set_duty':
        auto.pause_manual(cmd.actuator.value)
    duration = cmd.duration_ms if cmd.action == 'on' else 0
    command_id=uuid.uuid4().hex
    uptime_ms = device_service.estimated_uptime_ms(status)
    payload=dict(command_id=command_id,boot_id=status.boot_id,actuator=cmd.actuator.value,
                 action=cmd.action,duration_ms=duration,source='auto' if cmd.source == 'ai' else cmd.source,
                 deadline_uptime_ms=uptime_ms+15000)
    if cmd.action == "light_delays":
        payload.update(low_sec=cmd.low_sec, high_sec=cmd.high_sec)
    # Heartbeat settings may lag a preceding queued update; do not claim that an
    # on-command's actual duty is known before the board reports it.
    duty = cmd.duty_percent if cmd.action == 'set_duty' else None
    if cmd.action == 'set_duty':
        payload['duty_percent'] = duty
    # Commit before publishing: a fast board ACK must always find its record.
    with control_lock, SessionLocal() as db:
        row=ActuatorCommand(command_id=command_id,device_id=device_id,boot_id=status.boot_id,
                            actuator=cmd.actuator.value,action=cmd.action,duration_ms=duration,duty_percent=duty)
        db.add(row); db.commit()
        if cmd.actuator.value == "spray" and cmd.action == "on":
            auto.reserve_spray(command_id,cmd.source)
        if cmd.actuator.value in auto.PUMPS and cmd.source in ('auto', 'ai') and cmd.action=='on':
            auto.reserve_pump(command_id,cmd.actuator.value, ai=cmd.source == 'ai')
        try: sent=mqtt_client.publish_json(topics.topic_command(device_id),payload,qos=1)
        except Exception: sent=False
        if not sent:
            row.result='failed'; row.reason='MQTT 指令未发出'; db.commit()
            if row.actuator == 'spray' and row.action == 'on': auto.spray_ack(command_id,'failed',row.reason)
            if row.actuator == 'pump' and row.action == 'on':
                auto.hybrid_base_ack(command_id, 'failed', row.reason)
        return dict(sent=sent,command_id=command_id,record=serialize(row),device_id=device_id,
                    command=cmd.model_dump(mode='json'),reason=row.reason,
                    note='等待 S3 回执；输出设置成功不等同于测量到负载运转')

def acknowledge(topic, data):
    if not isinstance(data,dict): return
    if topic != topics.topic_command_ack(settings.device_id): return
    command_id=data.get('command_id')
    result=data.get('result')
    if not isinstance(command_id,str) or not isinstance(result,str) or result not in {'running','done','rejected','failed'}: return
    with control_lock, SessionLocal() as db:
        row=db.get(ActuatorCommand,command_id)
        if not row or data.get('boot_id') != row.boot_id or data.get('actuator') != row.actuator: return
        if row.result in TERMINAL and not (row.result == 'timeout' and result in TERMINAL): return
        if result == 'running' and row.action != 'on': return
        if row.result == 'running' and result in {'running','rejected'}: return
        row.result=result; row.updated_at=datetime.now()
        reason=data.get('reason','')
        row.reason=reason[:200] if isinstance(reason,str) else ''
        db.commit()
        device_service.mark_seen(row.device_id)
        if row.actuator == "spray" and row.action == "on":
            from app.services import automation_service
            automation_service.spray_ack(command_id,result,row.reason)
        if row.actuator == 'pump' and row.action == 'on':
            from app.services import automation_service
            automation_service.hybrid_base_ack(command_id, result, row.reason)

def history(limit=30):
    with control_lock, SessionLocal() as db:
        _expire(db)
        return [serialize(row) for row in db.scalars(select(ActuatorCommand).where(
            ActuatorCommand.device_id==settings.device_id).order_by(ActuatorCommand.ts.desc()).limit(limit))]
