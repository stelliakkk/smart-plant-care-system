# -*- coding: utf-8 -*-
"""
传感器数据服务
---------------------------------------------------------------------
负责: 上报数据入库、查询历史、阈值判断。

阈值判断的作用是给闭环控制提供输入 —— 但它只产出"建议",
真正的动作由 control_service 决策、由边缘端执行。
"""
import logging
import math
from threading import RLock
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import EcDemoReference, SensorReading
from app.db.session import SessionLocal
from app.schemas.telemetry import TelemetryPayload

logger = logging.getLogger(__name__)
ec_lock = RLock()
EC_SUPPLY_MV = 3300


def _conductance_ratio(reading: SensorReading) -> float | None:
    """G正比V/(Vs-V)，固定下拉电阻在相对基准的比值中抵消。"""
    mv, raw = reading.salinity_mv, reading.salinity_raw
    if (reading.data_source != "device" or reading.salinity_status != "raw_only"
            or mv is None or raw is None or not 50 <= mv <= 3050
            or not 32 <= raw <= 4000):
        return None
    return mv / (EC_SUPPLY_MV - mv)


def _apply_ec_estimate(db: Session, row: SensorReading) -> None:
    ratio = _conductance_ratio(row)
    if ratio is None:
        return
    reference = db.get(EcDemoReference, row.device_id)
    if reference is None:
        age = (datetime.now(row.ts.tzinfo) - row.ts).total_seconds()
        if not 0 <= age <= 15:
            return
        # 首次有效真实采样作为人为基准，和读数在同一事务中保存。
        reference = EcDemoReference(device_id=row.device_id, reading_id=row.id,
                                    voltage_mv=row.salinity_mv)
        db.add(reference)
    baseline_ratio = reference.voltage_mv / (EC_SUPPLY_MV - reference.voltage_mv)
    estimate = ratio / baseline_ratio
    if math.isfinite(estimate):
        row.ec_estimate = estimate
        row.ec_reference_id = reference.reading_id


def get_ec_reference(device_id: str | None = None) -> dict:
    with SessionLocal() as db:
        reference = db.get(EcDemoReference, device_id or settings.device_id)
        if reference is None:
            return {"available": False, "data": None}
        return {"available": True, "data": {
            "device_id": reference.device_id, "reading_id": reference.reading_id,
            "voltage_mv": reference.voltage_mv, "reference_ec": 1.0,
            "created_at": reference.created_at.isoformat(), "supply_mv": EC_SUPPLY_MV,
        }}


def reset_ec_reference(device_id: str | None = None) -> dict:
    identity = device_id or settings.device_id
    with ec_lock, SessionLocal() as db, db.begin():
        row = db.scalar(select(SensorReading).where(
            SensorReading.device_id == identity, SensorReading.data_source == "device"
        ).order_by(SensorReading.ts.desc(), SensorReading.id.desc()).limit(1))
        if row is None or not 0 <= (datetime.now() - row.ts).total_seconds() <= 15:
            raise ValueError("没有15秒内的真实设备采样，请等待设备在线后重试")
        if _conductance_ratio(row) is None:
            raise ValueError("盐分采样无效或接近ADC边界，请检查接线/电位器后重试")
        reference = db.get(EcDemoReference, identity)
        if reference is None:
            reference = EcDemoReference(device_id=identity)
            db.add(reference)
        reference.reading_id = row.id
        reference.voltage_mv = row.salinity_mv
        reference.created_at = datetime.now()
        # 不改写已保存的历史值；下一条真实采样起使用新基准。
    return get_ec_reference(identity)


def save_reading(payload: TelemetryPayload) -> int:
    """把一条上报数据写入数据库, 返回新记录的主键。"""
    with ec_lock:
        return _save_reading_locked(payload)


def _save_reading_locked(payload: TelemetryPayload) -> int:
    db: Session = SessionLocal()
    try:
        row = SensorReading(
            device_id=payload.device_id,
            data_source=payload.data_source,
            soil_moisture=payload.soil_moisture,
            soil_ec=payload.soil_ec,
            temperature=payload.temperature,
            light_lux=payload.light_lux,
            salinity_raw=payload.salinity_raw,
            salinity_mv=payload.salinity_mv,
            salinity_status=payload.salinity_status,
            temperature_status=payload.temperature_status,
        )
        # 没带时间就用数据库默认值(写入时的时间)
        if payload.ts is not None:
            row.ts = payload.ts

        db.add(row)
        db.flush()
        _apply_ec_estimate(db, row)
        db.commit()
        db.refresh(row)
        logger.info(
            "传感器数据入库 id=%s 湿度=%s%% 盐分=%s 温度=%s°C 光照=%s lux",
            row.id,
            row.soil_moisture,
            row.soil_ec,
            row.temperature,
            row.light_lux,
        )
        return int(row.id)
    except Exception:
        db.rollback()
        logger.exception("传感器数据入库失败")
        raise
    finally:
        db.close()


def get_latest(device_id: str | None = None) -> SensorReading | None:
    """取最新一条读数(前端总览页用)。"""
    device_id = device_id or settings.device_id
    db: Session = SessionLocal()
    try:
        stmt = (
            select(SensorReading)
            .where(SensorReading.device_id == device_id)
            .order_by(SensorReading.ts.desc(), SensorReading.id.desc())
            .limit(1)
        )
        return db.execute(stmt).scalar_one_or_none()
    finally:
        db.close()


def get_history(
    device_id: str | None = None,
    limit: int = 200,
    since: datetime | None = None,
    before_id: int | None = None,
) -> list[SensorReading]:
    """取历史读数, 按时间正序返回(前端画曲线用)。"""
    device_id = device_id or settings.device_id
    db: Session = SessionLocal()
    try:
        stmt = select(SensorReading).where(SensorReading.device_id == device_id)
        if not 1 <= limit <= 1000:
            raise ValueError('limit must be between 1 and 1000')
        if before_id is not None:
            cursor = db.get(SensorReading, before_id)
            if cursor is None or cursor.device_id != device_id:
                return []
            stmt = stmt.where((SensorReading.ts < cursor.ts) | ((SensorReading.ts == cursor.ts) & (SensorReading.id < cursor.id)))
        if since is not None:
            stmt = stmt.where(SensorReading.ts >= since)
        # 先按时间倒序取最近的 limit 条, 再反转成正序
        stmt = stmt.order_by(SensorReading.ts.desc(), SensorReading.id.desc()).limit(limit)
        rows = list(db.execute(stmt).scalars().all())
        rows.reverse()
        return rows
    finally:
        db.close()


def check_thresholds(reading: SensorReading) -> list[str]:
    """
    对照阈值给出一组"提示文本"。

    TODO(阶段 4): 阈值应该按植物种类配置, 而不是写死。
    现在先返回空列表, 保证骨架能跑通。
    """
    warnings: list[str] = []
    # 示例(待按植物种类调整):
    #   if reading.soil_moisture is not None and reading.soil_moisture < 25:
    #       warnings.append("土壤偏干, 建议补水")
    #   if reading.light_lux is not None and reading.light_lux < 100:
    #       warnings.append("光照不足, 建议补光")
    return warnings
