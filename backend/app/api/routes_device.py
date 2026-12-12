# -*- coding: utf-8 -*-
"""
设备接口
---------------------------------------------------------------------
GET  /api/device/status   查询边缘端在线状态
POST /api/device/command  下发执行器指令(前端手动控制走这里)
"""
import logging

from fastapi import APIRouter, Query, HTTPException

from app.schemas.device import CommandRequest, DeviceStatus, LightDelays, LightDelayCommand, DutyRequest, DutyCommand
from app.services import device_service, command_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/device", tags=["device"])


@router.get("/status", response_model=DeviceStatus, summary="查询边缘端在线状态")
def get_status(device_id: str | None = None) -> DeviceStatus:
    return device_service.get_status(device_id)


@router.post("/command", summary="下发执行器指令")
def send_command(cmd: CommandRequest, device_id: str | None = None) -> dict:
    """
    下发指令。

    返回 sent=true 只代表报文发出去了。边缘端可能因为本地安全策略
    (例如两泵互锁或指令过期)而拒绝执行, 那种情况要看 cmd_ack 的 reason。
    """
    logger.info("收到手动指令: %s", cmd.model_dump(mode="json"))
    return command_service.submit(cmd, device_id)


@router.get("/control-log", summary="执行器指令与板子回执")
def control_log(limit: int = Query(30, ge=1, le=100)):
    return {"items": command_service.history(limit)}


@router.post("/emergency-stop", summary="向四路输出发送关闭指令")
def emergency_stop():
    return command_service.stop_all()



from typing import Literal
from pydantic import BaseModel, StrictBool, StrictInt, Field
from app.services import automation_service

class ModeRequest(BaseModel):
    actuator: Literal['spray', 'grow_light', 'pump', 'fertilizer']
    enabled: StrictBool

@router.get('/automation')
def automation_status():
    return automation_service.status()

@router.post('/automation')
def automation_mode(request: ModeRequest):
    try: return automation_service.configure(request.actuator, request.enabled)
    except ValueError as exc: raise HTTPException(400,str(exc)) from None


@router.post('/automation/reset-counts', summary='清零 AI 连续判定次数')
def clear_automation_counts():
    return automation_service.clear_ai_counts()


@router.post('/automation/reset-spray-cooldown', summary='清除喷洒冷却')
def clear_spray_cooldown():
    try:
        return automation_service.clear_spray_cooldown()
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post('/automation/reset-pump-cooldown/{actuator}', summary='清除补水泵或施肥泵的 AI 冷却')
def clear_pump_cooldown(actuator: Literal['pump', 'fertilizer']):
    try:
        return automation_service.clear_pump_cooldown(actuator)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post('/light-delays')
def light_delays(request: LightDelays):
    return command_service.submit(LightDelayCommand(**request.model_dump()), internal=True)


@router.post('/duty', summary='设置灯光亮度或泵PWM占空比')
def set_duty(request: DutyRequest):
    return command_service.submit(DutyCommand(**request.model_dump()))


class PumpScheduleRequest(BaseModel):
    actuator: Literal['pump','fertilizer']
    interval_sec: StrictInt = Field(ge=60,le=604800)
    duration_ms: StrictInt = Field(ge=1,le=30000)

@router.post('/pump-schedule')
def pump_schedule(request: PumpScheduleRequest):
    return automation_service.configure_pump(request.actuator,request.interval_sec,request.duration_ms)


class PumpModeRequest(BaseModel):
    actuator: Literal['pump', 'fertilizer']
    mode: Literal['off', 'timed', 'ai', 'hybrid']


@router.post('/pump-mode')
def pump_mode(request: PumpModeRequest):
    try:
        return automation_service.set_pump_mode(request.actuator, request.mode)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
