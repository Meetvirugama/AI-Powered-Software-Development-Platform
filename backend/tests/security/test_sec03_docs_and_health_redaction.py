"""SEC-03: production hides interactive API docs and redacts public readiness telemetry."""

from __future__ import annotations

import uuid

import pytest
from app.api.v1 import health
from app.core.config import get_settings
from app.core.security import create_access_token
from app.main import api_docs_urls, app
from fastapi import FastAPI
from fastapi.testclient import TestClient

DOC_PATHS = ("/docs", "/redoc", "/openapi.json")


def _settings_for(env: str):
    # model_copy skips validation, so production-only required settings are not needed here.
    return get_settings().model_copy(update={"app_env": env})


@pytest.mark.parametrize("env", ["production", "prod"])
def test_sec03_docs_disabled_in_production(env: str) -> None:
    urls = api_docs_urls(_settings_for(env))
    assert urls == {"openapi_url": None, "docs_url": None, "redoc_url": None}

    prod_like_app = FastAPI(**urls)

    @prod_like_app.get("/ping")
    def _ping() -> dict[str, str]:
        return {"ok": "yes"}

    client = TestClient(prod_like_app)
    for path in DOC_PATHS:
        assert client.get(path).status_code == 404, f"{path} must not be served in production"
    assert client.get("/ping").status_code == 200


def test_sec03_docs_still_available_outside_production() -> None:
    assert api_docs_urls(_settings_for("development")) == {
        "openapi_url": "/openapi.json",
        "docs_url": "/docs",
        "redoc_url": "/redoc",
    }
    client = TestClient(app)  # the test app runs with APP_ENV=testing
    for path in DOC_PATHS:
        assert client.get(path).status_code == 200


@pytest.fixture
def accept_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Treat tokens as not revoked without needing Redis, so the role claim is what decides access."""
    from app.core import auth

    async def _not_revoked(_jti: str) -> bool:
        return False

    monkeypatch.setattr(auth, "_is_token_blocklisted_async", _not_revoked)


def _ready(client: TestClient, headers: dict[str, str] | None = None) -> dict:
    resp = client.get("/api/v1/health/ready", headers=headers or {})
    assert resp.status_code in (200, 503)
    return resp.json()


def test_sec03_unauthenticated_production_readiness_omits_operations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health, "get_settings", lambda: _settings_for("production"))
    body = _ready(TestClient(app))

    assert body["operations"] is None
    raw = str(body)
    for leaked in ("active_workers", "scanner_availability", "worker_versions", "current_job_id", "app_commit_sha"):
        assert leaked not in raw
    # Probes and the deploy smoke test still get the fields they read.
    assert body["status"] in ("ready", "degraded", "not_ready")
    assert "status" in body["database"]
    assert "status" in body["redis"]


@pytest.mark.parametrize("role", ["viewer", "developer"])
def test_sec03_non_admin_token_production_readiness_omits_operations(
    monkeypatch: pytest.MonkeyPatch, accept_tokens: None, role: str
) -> None:
    monkeypatch.setattr(health, "get_settings", lambda: _settings_for("production"))
    token, _ = create_access_token(user_id=uuid.uuid4(), role=role)
    body = _ready(TestClient(app), {"Authorization": f"Bearer {token}"})
    assert body["operations"] is None


def test_sec03_admin_token_production_readiness_keeps_operations(
    monkeypatch: pytest.MonkeyPatch, accept_tokens: None
) -> None:
    monkeypatch.setattr(health, "get_settings", lambda: _settings_for("production"))
    token, _ = create_access_token(user_id=uuid.uuid4(), role="admin")
    body = _ready(TestClient(app), {"Authorization": f"Bearer {token}"})

    ops = body["operations"]
    assert ops is not None
    assert "scanner_availability" in ops
    assert "active_workers" in ops


def test_sec03_non_production_readiness_keeps_operations() -> None:
    body = _ready(TestClient(app))
    assert body["operations"] is not None
    assert "scanner_availability" in body["operations"]
