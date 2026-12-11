# -*- coding: utf-8 -*-
"""
设备服务
---------------------------------------------------------------------
负责: 边缘端的在线状态维护、指令下发。

"在线"的判定方式:
    边缘端定期上报心跳, 后端记下最后一次收到的时间。
    查询时如果发现超过 OFFLINE_TIMEOUT_SEC 没动静, 就认为离线。

⚠️ 重要设计原则:
    后端显示"在线/离线"只是为了给用户看, 不能把它当成控制逻辑的前提。
    边缘端自己才是安全的最终负责人 —— 断网时它必须能独立按本地规则运行。
"""
import logging
from datetime import datetime, timedelta

from app.config import settings
from app.mqtt import topics
from app.mqtt.client import mqtt_client
from app.schemas.device import CommandRequest, DeviceStatus

logger = logging.getLogger(__name__)

# 多久没收到任何上行报文, 就判定为离线(秒)
OFFLINE_TIMEOUT_SEC = 30

# 设备状态先放内存(阶段 1 接上数据库后再持久化)
_status_cache: dict[str, DeviceStatus] = {}
_uptime_seen: dict[str, datetime] = {}


def mark_seen(
    device_id: str,
    rssi: int | None = None,
    uptime_s: int | None = None,
    fault: str | None = None,
    boot_id: str | None = None,
    control_ready: bool | None = None,
    actuators: dict | None = None,
    automation: dict | None = None,
    automation_ready: bool = False,
    low_sec: int | None = None, high_sec: int | None = None,
    timed_pumps_ready: bool | None = None,
    light_lux: float | None = None,
    light_fault: str = "",
    pwm_ready: bool | None = None,
    duty_settings: dict | None = None,
    duty_outputs: dict | None = None,
) -> DeviceStatus:
    """收到任何一条上行报文时调用, 刷新在线状态。"""
    now = datetime.now()
    status = _status_cache.get(device_id) or DeviceStatus(device_id=device_id)
    status.online = True
    status.last_seen = now
    if rssi is not None:
        status.rssi = rssi
    if uptime_s is not None:
        status.uptime_s = uptime_s
        _uptime_seen[device_id] = now
    if boot_id is not None:
        if status.boot_id != boot_id:
            status.light_delays=None
            status.automation_ready=False
            status.timed_pumps_ready=False
            status.automation={}
            status.actuators={}
            status.pwm_ready=False
            status.duty_settings={}
            status.duty_outputs={}
        status.boot_id = boot_id if isinstance(boot_id, str) else ""
    if control_ready is not None:
        status.control_ready = control_ready is True
    if isinstance(actuators, dict):
        status.actuators = {key: value for key, value in actuators.items()
                            if key in {"pump", "fertilizer", "spray", "grow_light"} and isinstance(value, bool)}
    if automation is not None:
        status.automation = {k:v for k,v in automation.items() if k in {"spray","grow_light","pump","fertilizer"} and isinstance(v,bool)}
        status.automation_ready = automation_ready is True
        status.light_lux = light_lux
        status.light_fault = light_fault
    if timed_pumps_ready is not None:
        from app.schemas.device import LightDelays
        valid = all(type(value) is int and 1 <= value <= 3600 for value in (low_sec, high_sec))
        status.light_delays = LightDelays(low_sec=low_sec, high_sec=high_sec) if valid else None
    if timed_pumps_ready is not None: status.timed_pumps_ready = timed_pumps_ready is True
    if pwm_ready is not None:
        names = {"pump", "fertilizer", "spray", "grow_light"}
        def valid_duties(values, minimum):
            return (isinstance(values, dict) and set(values) == names
                    and all(type(value) is int and minimum <= value <= 100 for value in values.values()))
        status.pwm_ready = (pwm_ready is True and valid_duties(duty_settings, 1)
                            and valid_duties(duty_outputs, 0))
        status.duty_settings = dict(duty_settings) if status.pwm_ready else {}
        status.duty_outputs = dict(duty_outputs) if status.pwm_ready else {}
    if fault is not None:
        status.fault = fault
    _status_cache[device_id] = status
    return status


def get_status(device_id: str | None = None) -> DeviceStatus:
    """查询设备状态(超时未上报自动判为离线)。"""
    device_id = device_id or settings.device_id
    status = _status_cache.get(device_id)
    if status is None:
        return DeviceStatus(device_id=device_id, online=False)
    if status.last_seen and datetime.now() - status.last_seen > timedelta(
        seconds=OFFLINE_TIMEOUT_SEC
    ):
        status.online = False
    return status


def estimated_uptime_ms(status: DeviceStatus) -> int:
    now = datetime.now()
    elapsed = now - _uptime_seen.get(status.device_id, now)
    return int(((status.uptime_s or 0) + elapsed.total_seconds()) * 1000)


def send_command(cmd: CommandRequest, device_id: str | None = None) -> bool:
    """Compatibility entry point; all callers share correlated command checks."""
    from app.services import command_service
    return command_service.submit(cmd, device_id)["sent"]
