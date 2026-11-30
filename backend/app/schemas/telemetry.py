# -*- coding: utf-8 -*-
"""
传感器数据契约
---------------------------------------------------------------------
TelemetryPayload 同时也是"边缘端上报格式"的权威定义:
ESP32 通过 MQTT 发上来的 JSON 必须能被它解析, 详见 docs/mqtt_topics.md
"""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt


class TelemetryPayload(BaseModel):
    """边缘端上报的一组传感器数据。"""

    device_id: str = Field(default="edge01", description="设备编号")
    ts: datetime | None = Field(default=None, description="采集时间, 缺省则用服务器时间")
    data_source: Literal["device", "simulated", "unknown"] = Field(
        default="device", description="数据来源：设备上报、模拟或历史来源未记录"
    )

    soil_moisture: float | None = Field(default=None, description="土壤湿度 %")
    soil_ec: float | None = Field(default=None, description="土壤盐分 mS/cm")
    temperature: float | None = Field(default=None, description="环境温度 °C")
    light_lux: float | None = Field(default=None, description="光照强度 lux")
    salinity_raw: StrictInt | None = Field(default=None, ge=0, le=4095, description="盐分ADC原始值，非EC")
    salinity_mv: StrictInt | None = Field(default=None, ge=0, le=4000, description="盐分模拟电压mV，非EC")
    salinity_status: Literal["raw_only", "unavailable", "read_error", "unknown"] = "unknown"
    temperature_status: Literal["ok", "not_detected", "read_error", "unknown"] = "unknown"


class SensorReadingOut(TelemetryPayload):
    """返回给前端的读数(多了数据库自增 id)。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    ec_estimate: float | None = Field(default=None, description="未标定的demo估算mS/cm，不用于控制")
    ec_reference_id: int | None = Field(default=None, description="估算采用的参考读数ID")
