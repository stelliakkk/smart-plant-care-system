"""Single-worker automation. All policy/command transactions share the command lock."""
import json
from datetime import datetime, timedelta
from sqlalchemy import select
from app.config import settings
from app.db.models import AutomationState, ActuatorCommand
from app.db.session import SessionLocal
from app.schemas.device import CommandRequest
from app.services import command_service as cs, device_service as ds

COOLDOWN = timedelta(hours=48)
MODE_KEYS={'grow_light':'light_auto','spray':'spray_auto','pump':'pump_auto','fertilizer':'fertilizer_auto'}
PUMPS=('pump','fertilizer')
AI_PUMP_DURATION_MS = 3000
AI_PAIR_WINDOW = timedelta(minutes=10)
AI_PUMP_COOLDOWN = {'pump': timedelta(minutes=30), 'fertilizer': timedelta(days=1)}
PUMP_LABELS = {'pump': '补水泵', 'fertilizer': '施肥泵'}
HYBRID_INTERVAL = timedelta(hours=24)
HYBRID_WAIT = timedelta(minutes=30)

def _schedule_default():
    return dict(interval_sec=0,duration_ms=0,next_run='',last_command='',last_reason='未配置清水演示参数',
                mode='timed', ai_count=0, ai_last_photo='', ai_eligible_after='', ai_cooldown_until='')

def pump_mode(state, actuator):
    return state['pump_schedules'][actuator]['mode'] if state[MODE_KEYS[actuator]] else 'off'

def _clear_pump_sequence(schedule):
    schedule.update(ai_count=0, ai_last_photo='')

def _load(db):
    row = db.get(AutomationState, settings.device_id)
    if row is None:
        row = AutomationState(device_id=settings.device_id, data='{}')
        db.add(row)
    state = dict(light_auto=False, spray_auto=False, count=0, last_record=0,
                 last_photo='', eligible_after='', cooldown_until='', last_command='', last_reason='尚未开启自动模式', events=[])
    state.update(json.loads(row.data))
    for name in PUMPS: state.setdefault(MODE_KEYS[name],False)
    schedules=state.setdefault('pump_schedules',{})
    for name in PUMPS:
        schedule=_schedule_default();schedule.update(schedules.get(name,{}));schedules[name]=schedule
    water = schedules['pump']
    water.setdefault('hybrid_base_command', '')
    water.setdefault('hybrid_observe_after', '')
    water.setdefault('hybrid_add_until', '')
    return row, state

def hybrid_base_duration(schedule):
    return schedule['duration_ms'] or AI_PUMP_DURATION_MS

def hybrid_add_block(schedule, now=None):
    now = datetime.now() if now is None else now
    after = schedule['hybrid_observe_after']
    if not after:
        return '等待本周期基础补水完成回执'
    if now < datetime.fromisoformat(after):
        return '基础补水后观察中，等待 30 分钟'
    until = schedule['hybrid_add_until']
    if until and now < datetime.fromisoformat(until):
        return '过去 24 小时已提交一次追加补水'
    next_run = schedule['next_run']
    if not next_run or datetime.fromisoformat(next_run) - now <= HYBRID_WAIT:
        return '临近下一次基础补水，跳过追加'
    return ''

def _save(db, row, state):
    row.data = json.dumps(state, ensure_ascii=False)
    db.commit()

def _event(state, reason, record_id=None, *, update_summary=True):
    if update_summary:
        state['last_reason'] = reason
    state['events'] = [dict(ts=datetime.now().isoformat(), reason=reason, record_id=record_id)] + state['events'][:99]

def status():
    with cs.control_lock, SessionLocal() as db:
        row, state = _load(db)
        _save(db, row, state)
        until = datetime.fromisoformat(state['cooldown_until']) if state['cooldown_until'] else datetime.min
        state['cooldown_remaining_sec'] = max(0, int((until-datetime.now()).total_seconds()))
        board = ds.get_status()
        state['board_modes'] = board.automation
        state['timed_pumps_ready'] = board.timed_pumps_ready and board.online
        for schedule in state['pump_schedules'].values():
            command=db.get(ActuatorCommand,schedule['last_command']) if schedule['last_command'] else None
            schedule['last_command_status']=cs.serialize(command) if command else None
        state['pump_modes'] = {name: pump_mode(state, name) for name in PUMPS}
        state['hybrid_base_duration_ms'] = hybrid_base_duration(state['pump_schedules']['pump'])
        state['ai_pump_duration_ms'] = AI_PUMP_DURATION_MS
        state['automation_ready'] = board.automation_ready and board.online
        state['light_lux'] = board.light_lux
        state['light_fault'] = board.light_fault
        command=db.get(ActuatorCommand,state['last_command']) if state['last_command'] else None
        state['spray_command_status'] = cs.serialize(command) if command else None
        state['thresholds'] = dict(on_lux=100, on_sec=10, off_lux=300, off_sec=30)
        return state

def configure(actuator, enabled):
    if actuator in PUMPS:
        return set_pump_mode(actuator, 'timed' if enabled else 'off')
    with cs.control_lock, SessionLocal() as db:
        row, state = _load(db)
        if actuator not in MODE_KEYS: raise ValueError('不支持的执行器')
        state[MODE_KEYS[actuator]] = enabled
        if actuator == 'spray':
            state['count'] = 0
            state['last_photo'] = ''
            state['eligible_after'] = datetime.now().isoformat()
        _event(state, f'{actuator} 自动模式'+('开启，等待设备确认' if enabled else '暂停'))
        _save(db, row, state)
        reconcile()
        return status()

def set_pump_mode(actuator, mode):
    if actuator not in PUMPS or (mode not in ('off', 'timed', 'ai') and (actuator, mode) != ('pump', 'hybrid')):
        raise ValueError('不支持的泵或模式')
    with cs.control_lock, SessionLocal() as db:
        row, state = _load(db)
        schedule = state['pump_schedules'][actuator]
        if mode == 'hybrid' and pump_mode(state, actuator) == 'hybrid':
            return status()
        if mode == 'timed' and not (60 <= schedule['interval_sec'] <= 604800 and 1 <= schedule['duration_ms'] <= 30000):
            raise ValueError('请先保存定时间隔与运行时长')
        now = datetime.now()
        state[MODE_KEYS[actuator]] = mode != 'off'
        _clear_pump_sequence(schedule)
        schedule['mode'] = mode
        schedule['ai_eligible_after'] = now.isoformat()
        schedule['next_run'] = (now + timedelta(seconds=schedule['interval_sec'])).isoformat() if mode == 'timed' else ''
        if mode == 'hybrid':
            schedule.update(next_run=(now + HYBRID_INTERVAL).isoformat(),
                            hybrid_base_command='', hybrid_observe_after='')
        schedule['last_reason'] = {
            'off': '自动已关闭', 'timed': '定时已启用，重新计时', 'ai': 'AI 自动已启用，等待新照片',
            'hybrid': '24 小时后首次基础补水，完成后开始观察',
        }[mode]
        _event(state, f'{PUMP_LABELS[actuator]}：{schedule["last_reason"]}', update_summary=False)
        _save(db, row, state)
        reconcile()
        return status()

def pause_manual(actuator):
    if actuator not in MODE_KEYS: return
    with cs.control_lock, SessionLocal() as db:
        row, state = _load(db)
        state[MODE_KEYS[actuator]] = False
        if actuator in PUMPS:
            schedule = state['pump_schedules'][actuator]
            _clear_pump_sequence(schedule)
            schedule.update(mode='off', next_run='', last_reason='手动操作，自动暂停')
        if actuator == 'spray':
            state['count'] = 0
            state['eligible_after'] = datetime.now().isoformat()
        _event(state, f'{actuator} 手动操作，暂停该路自动模式')
        _save(db, row, state)

def reconcile():
    """Heartbeat reconciliation retries unconfirmed policy changes; never retries spraying."""
    with cs.control_lock:
        board = ds.get_status()
        if not board.online or not board.automation_ready: return
        state = status()
        for actuator,key in MODE_KEYS.items():
            if actuator in PUMPS and not board.timed_pumps_ready: continue
            desired = state[key]
            if board.automation.get(actuator) is desired: continue
            recent = cs.history(30)
            if any(r['actuator']==actuator and r['action'] in ('auto_on','auto_off') and
                   r['result']=='pending' for r in recent): continue
            cs.submit(CommandRequest(actuator=actuator, action='auto_on' if desired else 'auto_off'), internal=True)

def reserve_spray(command_id, source="manual"):
    with SessionLocal() as db:
        row, state = _load(db)
        state['reservation_previous_until'] = state['cooldown_until']
        state.update(last_command=command_id, cooldown_until=(datetime.now()+COOLDOWN).isoformat(), count=0)
        _event(state, '喷洒指令待确认，保守冷却 48 小时', state['last_record'] if source=='auto' else None)
        state['events'][0].update(command_id=command_id,source=source)
        _save(db, row, state)

def spray_ack(command_id, result, reason):
    with SessionLocal() as db:
        row, state = _load(db)
        if state['last_command'] != command_id or not state['cooldown_until']: return
        if result == 'running':
            state['cooldown_until'] = (datetime.now()+COOLDOWN).isoformat()
            _event(state, 'S3 确认输出开启，冷却 48 小时')
        elif result == 'rejected' or reason in ('MQTT 指令未发出','output_start_failed'):
            state['cooldown_until'] = state.get('reservation_previous_until','')
            _event(state, '喷洒未执行，重新累计检测')
        elif result == 'done': _event(state, 'S3 确认输出关闭，继续冷却')
        else: _event(state, '喷洒执行情况未知或异常，保留冷却')
        _save(db, row, state)

def _outside_ai_window(last, photo_time):
    return last is not None and not timedelta(0) < photo_time - last <= AI_PAIR_WINDOW


def _failed_photo_reason(count, expired):
    if expired:
        return '抓拍或分析失败，上一张判定已超时，计数归零'
    return f'跳过失败记录，保留 AI 判定次数 {count}/2'


def _evaluate_ai_pumps(state, record, photo_time, now, board):
    ready = []
    result = record.get('result') or {}
    fresh = record.get('status') == 'done' and 0 <= (now - photo_time).total_seconds() <= 180
    for actuator in PUMPS:
        mode = pump_mode(state, actuator)
        if mode not in ('ai', 'hybrid'):
            continue
        schedule = state['pump_schedules'][actuator]
        last = datetime.fromisoformat(schedule['ai_last_photo']) if schedule['ai_last_photo'] else None
        since = datetime.fromisoformat(schedule['ai_eligible_after']) if schedule['ai_eligible_after'] else datetime.min
        until = datetime.fromisoformat(schedule['ai_cooldown_until']) if schedule['ai_cooldown_until'] else datetime.min
        out_of_sequence = _outside_ai_window(last, photo_time)
        if out_of_sequence:
            _clear_pump_sequence(schedule)
        if record.get('status') == 'error':
            reason = _failed_photo_reason(schedule['ai_count'], out_of_sequence)
            schedule['last_reason'] = reason
            _event(state, f'{PUMP_LABELS[actuator]}：{reason}', record['id'], update_summary=False)
            continue
        reason = ''
        if not fresh or photo_time <= since:
            reason = '照片过期或分析无效，计数归零'
        elif mode == 'hybrid':
            reason = hybrid_add_block(schedule, now)
            if not reason and photo_time < datetime.fromisoformat(schedule['hybrid_observe_after']):
                reason = '观察期内的照片不计入'
        elif now < until or photo_time < until:
            reason = '冷却中，等待冷却后的新照片'
        if not reason and (not board.online or not cs.mqtt_client.connected
                           or not board.timed_pumps_ready or not board.automation.get(actuator)):
            reason = '设备离线或自动模式尚未确认，计数归零'
        if not reason and actuator == 'pump' and result.get('water_status') != 'dry_signs':
            reason = '本张未判为缺水，计数归零'
        elif not reason and actuator == 'fertilizer' and result.get('water_status') == 'excess_signs':
            reason = '本张有过水迹象，跳过施肥并清零'
        elif not reason and actuator == 'fertilizer' and result.get('nutrient_status') != 'deficiency_signs':
            reason = '本张未判为缺素，计数归零'

        if reason:
            _clear_pump_sequence(schedule)
        else:
            schedule['ai_count'] += 1
            schedule['ai_last_photo'] = photo_time.isoformat()
            reason = f'连续 AI 判定 {schedule["ai_count"]}/2'
            if schedule['ai_count'] >= 2:
                ready.append(actuator)
                _clear_pump_sequence(schedule)
        schedule['last_reason'] = reason
        _event(state, f'{PUMP_LABELS[actuator]}：{reason}', record['id'], update_summary=False)

    if not ready:
        return None
    if ready[0] == 'pump' and pump_mode(state, 'fertilizer') == 'ai':
        fertilizer = state['pump_schedules']['fertilizer']
        had_candidate = fertilizer['ai_count'] > 0 or 'fertilizer' in ready
        _clear_pump_sequence(fertilizer)
        fertilizer['ai_eligible_after'] = now.isoformat()
        if had_candidate:
            reason = '补水优先，施肥等待新照片重新累计'
            fertilizer['last_reason'] = reason
            _event(state, reason, record['id'], update_summary=False)
    return ready[0]

def evaluate(record):
    if record.get('source') not in ('scheduled', 'manual'): return
    with cs.control_lock, SessionLocal() as db:
        row, state = _load(db)
        if record['id'] <= state['last_record']: return
        state['last_record'] = record['id']
        now = datetime.now()
        until = datetime.fromisoformat(state['cooldown_until']) if state['cooldown_until'] else datetime.min
        result = record.get('result') or {}
        photo_time = record['ts']
        if isinstance(photo_time,str): photo_time = datetime.fromisoformat(photo_time)
        last = datetime.fromisoformat(state['last_photo']) if state['last_photo'] else None
        out_of_sequence = _outside_ai_window(last, photo_time)
        if out_of_sequence:
            state.update(count=0, last_photo='')
        failed = record.get('status') == 'error'
        valid = (record.get('status')=='done' and result.get('pest_status')=='detected' and
                 bool(result.get('pest_evidence','').strip()) and 0 <= (now-photo_time).total_seconds() <= 180)
        board = ds.get_status()
        reason = ''
        if failed: reason = _failed_photo_reason(state['count'], out_of_sequence)
        elif not state['spray_auto']: reason='自动喷洒暂停'
        elif now < until: reason='冷却中，未喷洒'
        elif photo_time < until or (state['eligible_after'] and photo_time <= datetime.fromisoformat(state['eligible_after'])): reason='旧照片不计入当前检测周期'
        elif not valid: reason='无明确虫害或分析无效，连续检测清零'
        elif not board.online or not board.automation_ready or not board.automation.get('spray'): reason='S3 离线或自动模式尚未确认'
        elif board.actuators.get('spray') is not False: reason='农药泵状态未知或正在运行'
        if reason and not failed:
            state['count']=0; state['last_photo']=''
        elif not reason:
            state['count'] += 1; state['last_photo']=photo_time.isoformat()
            reason=f'明确虫害，连续检测 {state["count"]}/2'
        _event(state, reason, record['id'])
        trigger = not failed and state['count'] >= 2
        if trigger: state['count']=0; state['last_photo']=''
        ai_pump = _evaluate_ai_pumps(state, record, photo_time, now, board)
        _save(db, row, state)
        if trigger:
            response = cs.submit(CommandRequest(actuator='spray',action='on',duration_ms=2000,source='auto'), internal=True)
            if not response['sent']:
                row, state = _load(db)
                _event(state, response.get('reason','指令未发出'),record['id']); _save(db,row,state)
        if ai_pump:
            response = cs.submit(CommandRequest(actuator=ai_pump, action='on',
                                                duration_ms=AI_PUMP_DURATION_MS, source='ai'), internal=True)
            if not response['sent']:
                row, state = _load(db)
                reason = f'{response["reason"]}，本次跳过'
                state['pump_schedules'][ai_pump]['last_reason'] = reason
                _event(state, f'{PUMP_LABELS[ai_pump]}：{reason}', record['id'], update_summary=False)
                _save(db, row, state)

def _clear_ai_sequences(state, eligible_after):
    state.update(count=0, last_photo='', eligible_after=eligible_after)
    for name in PUMPS:
        schedule = state['pump_schedules'][name]
        _clear_pump_sequence(schedule)
        schedule['ai_eligible_after'] = eligible_after


def clear_ai_counts():
    with cs.control_lock, SessionLocal() as db:
        row, state = _load(db)
        _clear_ai_sequences(state, datetime.now().isoformat())
        reason = '操作员已清零 AI 判定次数，等待新照片'
        for name in PUMPS:
            if pump_mode(state, name) in ('ai', 'hybrid'):
                state['pump_schedules'][name]['last_reason'] = reason
        _event(state, reason)
        _save(db, row, state)
        return status()


def clear_spray_cooldown():
    with cs.control_lock, SessionLocal() as db:
        row, state = _load(db)
        now = datetime.now()
        if state['cooldown_until'] and datetime.fromisoformat(state['cooldown_until']) > now:
            board = ds.get_status()
            command = db.get(ActuatorCommand, state['last_command']) if state['last_command'] else None
            if not board.online or board.actuators.get('spray') is not False:
                raise ValueError('请等 S3 在线并确认农药泵已关闭')
            if command and command.result in ('pending', 'running'):
                raise ValueError('喷洒指令仍在执行或等待回执，请稍后重试')
            state.update(cooldown_until='', reservation_previous_until='', count=0,
                         last_photo='', eligible_after=now.isoformat())
            _event(state, '操作员已清除喷洒冷却，等待新照片')
            _save(db, row, state)
        return status()


def clear_pump_cooldown(actuator):
    with cs.control_lock, SessionLocal() as db:
        row, state = _load(db)
        schedule = state['pump_schedules'][actuator]
        now = datetime.now()
        until = schedule['ai_cooldown_until']
        if until and datetime.fromisoformat(until) > now:
            board = ds.get_status()
            label = PUMP_LABELS[actuator]
            if not board.online or board.actuators.get(actuator) is not False:
                raise ValueError(f'请等 S3 在线并确认{label}已关闭')
            active = db.scalar(select(ActuatorCommand.command_id).where(
                ActuatorCommand.device_id == settings.device_id, ActuatorCommand.boot_id == board.boot_id,
                ActuatorCommand.actuator == actuator, ActuatorCommand.action == 'on',
                ActuatorCommand.result.in_(('pending', 'running'))).limit(1))
            if active:
                raise ValueError(f'{label}指令仍在执行或等待回执，请稍后重试')
            _clear_pump_sequence(schedule)
            reason = '操作员已清除 AI 冷却，等待新照片'
            schedule.update(ai_cooldown_until='', ai_eligible_after=now.isoformat(), last_reason=reason)
            _event(state, f'{label}：{reason}', update_summary=False)
            _save(db, row, state)
        return status()


def reset_sequence():
    with cs.control_lock, SessionLocal() as db:
        row, state = _load(db)
        now = datetime.now()
        _clear_ai_sequences(state, now.isoformat())
        for name in PUMPS:
            schedule=state['pump_schedules'][name]
            mode = pump_mode(state, name)
            if mode == 'hybrid':
                due = datetime.fromisoformat(schedule['next_run']) if schedule['next_run'] else now + HYBRID_INTERVAL
                if due <= now:
                    due += HYBRID_INTERVAL * ((now - due) // HYBRID_INTERVAL + 1)
                    schedule.update(hybrid_base_command='', hybrid_observe_after='')
                schedule['next_run'] = due.isoformat()
                schedule['last_reason'] = '服务或 S3 重启，保留计划与追加额度，等待新照片'
            else:
                schedule['next_run'] = (now + timedelta(seconds=schedule['interval_sec'])).isoformat() if mode == 'timed' and schedule['interval_sec'] else ''
            if mode == 'timed': schedule['last_reason']='服务或S3重启，重新计时，不补发'
            if mode == 'ai': schedule['last_reason']='服务或S3重启，等待新照片'
        _save(db,row,state)

def observe_light(data):
    """Journal changed board reports, without claiming measured lamp output."""
    modes=data.get('automation') or {}
    outputs=data.get('actuators') or {}
    value=outputs.get('grow_light')
    if not isinstance(value,bool): return
    with cs.control_lock, SessionLocal() as db:
        row,state=_load(db)
        previous=state.get('light_report')
        state['light_report']=value
        fault=data.get('light_fault','')
        if modes.get('grow_light') is True and (previous is not value or fault!=state.get('light_report_fault','')):
            reason='S3 报告自动补光输出'+('开启' if value else '关闭')
            if fault: reason+='：'+fault
            else: reason+=f'，光照 {data.get("light_lux")} lux'
            _event(state,reason)
        state['light_report_fault']=fault
        _save(db,row,state)

def configure_pump(actuator, interval_sec, duration_ms):
    if actuator not in PUMPS or type(interval_sec) is not int or type(duration_ms) is not int or not 60<=interval_sec<=604800 or not 1<=duration_ms<=30000:
        raise ValueError('定时间隔60～604800秒，运行时长1～30000毫秒')
    with cs.control_lock, SessionLocal() as db:
        row,state=_load(db)
        state[MODE_KEYS[actuator]]=False
        schedule=state['pump_schedules'][actuator]
        _clear_pump_sequence(schedule)
        schedule.update(interval_sec=interval_sec,duration_ms=duration_ms,mode='off',next_run='',
                        last_reason='参数已保存，选择定时后开始计时')
        _event(state,f'{actuator} 清水演示参数已保存，自动暂停')
        _save(db,row,state)
        reconcile()
        return status()

def reserve_pump(command_id, actuator, *, ai=False):
    # Caller holds command lock, and command is already durable before MQTT publish.
    with SessionLocal() as db:
        row,state=_load(db)
        schedule=state['pump_schedules'][actuator]
        schedule['last_command']=command_id
        hybrid = pump_mode(state, actuator) == 'hybrid'
        if ai:
            schedule['ai_cooldown_until'] = (datetime.now() + AI_PUMP_COOLDOWN[actuator]).isoformat()
            if hybrid:
                schedule['hybrid_add_until'] = (datetime.now() + HYBRID_INTERVAL).isoformat()
            schedule['last_reason'] = '追加补水 3 秒，等待 S3 回执' if hybrid else 'AI 清水演示 3 秒，等待 S3 回执'
            _event(state, f'{PUMP_LABELS[actuator]}：{schedule["last_reason"]}', state['last_record'],
                   update_summary=False)
            state['events'][0].update(command_id=command_id, source='ai')
            _save(db, row, state)
            return
        if hybrid:
            schedule['hybrid_base_command'] = command_id
        schedule['last_reason'] = '基础补水已提交，等待 S3 完成回执' if hybrid else '定时指令已提交，等待S3确认'
        # Persist the turn before publishing, including uncertain/failed attempts.
        # The next contention must not always favor the first pump in PUMPS.
        state['last_scheduled_pump']=actuator
        _event(state,f'{actuator} 定时清水演示指令待确认')
        state['events'][0]['command_id']=command_id
        _save(db,row,state)

def hybrid_base_ack(command_id, result, reason):
    with SessionLocal() as db:
        row, state = _load(db)
        schedule = state['pump_schedules']['pump']
        if pump_mode(state, 'pump') != 'hybrid' or schedule['hybrid_base_command'] != command_id:
            return
        if result == 'running':
            return
        schedule['hybrid_base_command'] = ''
        if result == 'done' and reason == 'duration_elapsed':
            schedule['hybrid_observe_after'] = (datetime.now() + HYBRID_WAIT).isoformat()
            message = 'S3 确认基础补水到时关闭，开始观察 30 分钟'
        else:
            message = '基础补水未确认按时完成，本周期不追加'
        schedule['last_reason'] = message
        _event(state, f'补水泵：{message}', update_summary=False)
        _save(db, row, state)

def pump_tick():
    """Consume each due occurrence before publish; never replay missed/uncertain actions."""
    with cs.control_lock:
        with SessionLocal() as db:
            _,state=_load(db)
            last=state.get('last_scheduled_pump')
        order=PUMPS[::-1] if last==PUMPS[0] else PUMPS
        for name in order:
            with SessionLocal() as db:
                row,state=_load(db);schedule=state['pump_schedules'][name]
                mode = pump_mode(state, name)
                if mode not in ('timed', 'hybrid') or not schedule['next_run']: continue
                now=datetime.now()
                due = datetime.fromisoformat(schedule['next_run'])
                if now < due: continue
                # Rebase, rather than looping over missed intervals after downtime.
                if mode == 'hybrid':
                    schedule['next_run'] = (due + HYBRID_INTERVAL * ((now - due) // HYBRID_INTERVAL + 1)).isoformat()
                    _clear_pump_sequence(schedule)
                    schedule.update(hybrid_base_command='', hybrid_observe_after='')
                else:
                    schedule['next_run'] = (now + timedelta(seconds=schedule['interval_sec'])).isoformat()
                board=ds.get_status()
                reason=''
                if not board.online: reason='设备离线，本次跳过'
                elif not board.timed_pumps_ready: reason='固件不支持定时泵，本次跳过'
                elif not board.automation.get(name): reason='板端自动模式未确认，本次跳过'
                schedule['last_reason']=reason or '本次定时机会已受理'
                _save(db,row,state)
                duration = hybrid_base_duration(schedule) if mode == 'hybrid' else schedule['duration_ms']
            if reason:
                with SessionLocal() as db:
                    row,state=_load(db);_event(state,f'{name}：{reason}');_save(db,row,state)
                continue
            response=cs.submit(CommandRequest(actuator=name,action='on',duration_ms=duration,source='auto'),internal=True)
            if not response['sent']:
                with SessionLocal() as db:
                    row,state=_load(db)
                    reason=response.get('reason','指令未发出')
                    state['pump_schedules'][name]['last_reason']=reason+'，本次跳过'
                    _event(state,f'{name}：{reason}，本次跳过');_save(db,row,state)
