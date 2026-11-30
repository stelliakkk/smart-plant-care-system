"""EC演示基准：隔离数据库，不启动MQTT或执行器。"""
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.access import AccessMiddleware
from app.api.routes_telemetry import router
from app.core.access import credentials
from app.db import session as dbmodule
from app.db.models import SensorReading
from app.schemas.telemetry import TelemetryPayload
from app.services import telemetry_service as service


@pytest.fixture
def database(monkeypatch):
    engine = create_engine('sqlite://', poolclass=StaticPool,
                           connect_args={'check_same_thread': False})
    # 模拟升级前数据库，检查新增列和重复迁移都保留历史。
    with engine.begin() as connection:
        connection.execute(text('''CREATE TABLE sensor_reading (
            id INTEGER PRIMARY KEY, device_id VARCHAR(32), ts DATETIME,
            data_source VARCHAR(16), soil_moisture FLOAT, soil_ec FLOAT,
            temperature FLOAT, light_lux FLOAT, salinity_raw INTEGER, salinity_mv INTEGER,
            salinity_status VARCHAR(24), temperature_status VARCHAR(24))'''))
        connection.execute(text("INSERT INTO sensor_reading VALUES "
            "(1,'old',CURRENT_TIMESTAMP,'device',NULL,NULL,NULL,NULL,1200,1000,'raw_only','unknown')"))
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(dbmodule, 'engine', engine)
    monkeypatch.setattr(service, 'SessionLocal', factory)
    dbmodule.init_db()
    dbmodule.init_db()
    yield factory
    engine.dispose()


def add(mv=1000, raw=1200, **values):
    return service.save_reading(TelemetryPayload(
        device_id=values.pop('device_id', 'edge01'), salinity_mv=mv, salinity_raw=raw,
        salinity_status=values.pop('salinity_status', 'raw_only'), **values))


def test_migration_reference_ratio_and_history(database):
    with database() as db:
        old = db.get(SensorReading, 1)
        assert old.ec_estimate is None and old.ec_reference_id is None
    reference_id = add()
    assert service.get_latest().ec_estimate == 1.0
    assert service.get_latest().soil_ec is None
    changed_id = add(mv=1650, raw=2000)
    assert service.get_latest().ec_estimate == pytest.approx(2.3)
    assert service.get_latest().ec_reference_id == reference_id
    # 同一数据在独立Session中仍能读取参考；重设不改写旧估算。
    assert service.get_ec_reference()['data']['reading_id'] == reference_id
    service.reset_ec_reference()
    add(mv=1650, raw=2000)
    assert service.get_latest().ec_estimate == 1.0
    with database() as db:
        assert db.get(SensorReading, changed_id).ec_estimate == pytest.approx(2.3)
    add(device_id='other')
    assert service.get_latest('other').ec_estimate == 1.0
    assert service.get_ec_reference()['data']['reading_id'] == changed_id


@pytest.mark.parametrize('values', [
    {'data_source': 'simulated'}, {'data_source': 'unknown'},
    {'ts': datetime.now() - timedelta(minutes=1)},
    {'mv': 0, 'raw': 0}, {'mv': 3100}, {'raw': 4095},
    {'salinity_status': 'read_error'}, {'mv': None, 'raw': None},
])
def test_invalid_samples_do_not_establish_reference(database, values):
    add(**values)
    assert service.get_latest().ec_estimate is None
    assert not service.get_ec_reference()['available']


def test_reset_rejects_invalid_latest_and_old_sample(database):
    add()
    add(mv=0, raw=0)
    with pytest.raises(ValueError):
        service.reset_ec_reference()
    add(device_id='stale', ts=datetime.now() - timedelta(minutes=1))
    with pytest.raises(ValueError):
        service.reset_ec_reference('stale')
    add(mv=0, raw=0)
    assert service.get_latest().ec_estimate is None


def test_api_contract_and_roles(database):
    app = FastAPI()
    app.add_middleware(AccessMiddleware)
    app.include_router(router, prefix='/api')
    with TestClient(app) as client:
        viewer = {'Authorization': 'Bearer ' + credentials()['viewer']}
        operator = {'Authorization': 'Bearer ' + credentials()['operator']}
        path = '/api/telemetry/ec-demo-reference'
        assert client.get(path).status_code == 401
        assert client.post(path, headers=viewer).status_code == 403
        assert client.post(path, headers=operator).status_code == 400
        add()
        assert client.post(path, headers=operator).status_code == 200
        data = client.get('/api/telemetry/latest', headers=viewer).json()['data']
        assert data['ec_estimate'] == 1.0
        assert data['soil_ec'] is None
        assert client.get('/api/telemetry/history', headers=viewer).status_code == 200
