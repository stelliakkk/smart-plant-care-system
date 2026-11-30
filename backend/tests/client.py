from fastapi.testclient import TestClient
from app.core.access import credentials

def operator_client(app):
    return TestClient(app, headers={"Authorization": "Bearer " + credentials()["operator"]})
