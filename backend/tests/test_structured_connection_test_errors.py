"""/structured/connections/test: own validation messages shown, raw driver errors kept server-side."""
from __future__ import annotations

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api import structured as structured_api
from app.core.auth import require_auth
from app.services import structured_service


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(structured_api.router, prefix="/api/v1", dependencies=[Depends(require_auth)])
    app.dependency_overrides[require_auth] = lambda: "tenant_a"
    return TestClient(app)


def test_validation_error_is_returned_to_the_user(tmp_path):
    with _client() as client:
        response = client.post(
            "/api/v1/structured/connections/test",
            json={"engine": "sqlite", "sqlite_path": str(tmp_path / "missing.sqlite3")},
        )
    assert response.status_code == 400
    assert response.json()["detail"] == "sqlite database path not found"


def test_driver_error_text_is_not_returned(monkeypatch):
    def boom(_payload):
        raise RuntimeError('connection to server at "10.9.8.7", port 5432 failed: FATAL: password authentication failed')

    monkeypatch.setattr(structured_service, "test_connection", boom)
    with _client() as client:
        response = client.post(
            "/api/v1/structured/connections/test",
            json={"engine": "postgres", "host": "10.9.8.7", "port": 5432},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["engine"] == "postgres"
    assert "10.9.8.7" not in body["message"]
    assert "FATAL" not in body["message"]
