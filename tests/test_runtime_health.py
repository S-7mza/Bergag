from fastapi.testclient import TestClient
from src.api.main import app


def test_health_live_and_security_headers():
    client = TestClient(app)
    res = client.get("/health/live")
    assert res.status_code == 200
    assert res.json()["status"] == "ok"
    assert res.headers.get("X-Request-ID")
    assert res.headers.get("X-Process-Time-Ms")
    assert res.headers.get("X-Content-Type-Options") == "nosniff"
