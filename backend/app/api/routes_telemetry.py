# -*- coding: utf-8 -*-
"""
传感器数据接口
---------------------------------------------------------------------
GET  /api/telemetry/latest    最新一条读数(总览页)
GET  /api/telemetry/history   历史读数(曲线页)
POST /api/telemetry/simulate  手动塞一条假数据 —— 调试前端时非常好用,
                              不用等真实硬件上报
"""
import logging

from fastapi import APIRouter, HTTPException, Query

from app.schemas.telemetry import SensorReadingOut, TelemetryPayload
from app.services import telemetry_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/telemetry", tags=["telemetry"])


@router.get("/ec-demo-reference", summary="未标定EC演示基准")
def get_ec_demo_reference(device_id: str | None = None) -> dict:
    return telemetry_service.get_ec_reference(device_id)


@router.post("/ec-demo-reference", summary="将当前真实采样人为设为1mS/cm")
def reset_ec_demo_reference(device_id: str | None = None) -> dict:
    try:
        return telemetry_service.reset_ec_reference(device_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/latest", summary="最新一条传感器读数")
def get_latest(device_id: str | None = None) -> dict:
    row = telemetry_service.get_latest(device_id)
    if row is None:
        return {"available": False, "data": None}
    return {
        "available": True,
        "data": SensorReadingOut.model_validate(row).model_dump(mode="json"),
    }


@router.get("/history", summary="历史传感器读数")
def get_history(device_id: str | None = None, limit: int = Query(200, ge=1, le=1000), before_id: int | None = Query(None, ge=1)) -> dict:
    rows = telemetry_service.get_history(device_id, limit=limit, before_id=before_id)
    return {
        "count": len(rows),
        "next_cursor": rows[0].id if len(rows) == limit else None,
        "data": [
            SensorReadingOut.model_validate(r).model_dump(mode="json") for r in rows
        ],
    }


@router.post("/simulate", summary="手动写入一条模拟数据(调试用)")
def simulate(payload: TelemetryPayload) -> dict:
    """把一条数据按真实流程入库, 方便在没有硬件时联调前端。"""
    new_id = telemetry_service.save_reading(payload.model_copy(update={"data_source": "simulated"}))
    # TODO(阶段 2): 这里之后还要顺手做阈值判断 + WebSocket 推送给前端
    return {"saved": True, "id": new_id}
