"""Tests for the application health check endpoint and test infrastructure.

Validates that:
- GET /health returns 200 OK and expected JSON schema.
- Asynchronous client (httpx) works as expected against the endpoint.
- Health checks do not require JWT authentication or database connectivity.
- Request ID middleware generates and propagates X-Request-ID headers.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
import httpx

from app.schemas.health import HealthResponse


def test_health_check_returns_200_and_correct_json(client: TestClient) -> None:
    """Synchronous test verifying GET /health returns 200 and expected metadata."""
    response = client.get("/health")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert "version" in data
    assert data["version"] == "1.0.0"


@pytest.mark.asyncio
async def test_health_check_async_client(async_client: httpx.AsyncClient) -> None:
    """Asynchronous test verifying GET /health via httpx.AsyncClient."""
    response = await async_client.get("/health")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["version"] == "1.0.0"


def test_api_v1_health_check_returns_200(client: TestClient) -> None:
    """Verify versioned endpoint /api/v1/health also succeeds without auth."""
    response = client.get("/api/v1/health")

    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["version"] == "1.0.0"


def test_health_check_does_not_require_jwt(client: TestClient) -> None:
    """Verify health check is public and accessible without Authorization headers."""
    response = client.get("/health", headers={})
    assert response.status_code == 200


def test_health_check_propagates_request_id(client: TestClient) -> None:
    """Verify RequestIdMiddleware adds an X-Request-ID response header."""
    custom_id = "test-request-id-12345"
    response = client.get("/health", headers={"x-request-id": custom_id})

    assert response.status_code == 200
    assert response.headers.get("x-request-id") == custom_id


def test_health_response_model() -> None:
    """Unit test for the HealthResponse Pydantic model serialization."""
    model = HealthResponse(status="ok", version="1.0.0")
    assert model.status == "ok"
    assert model.version == "1.0.0"
    serialized = model.model_dump()
    assert serialized == {"status": "ok", "version": "1.0.0"}


def test_health_live_endpoint(client: TestClient) -> None:
    """Verify GET /health/live returns 200 without requiring DB or auth."""
    res = client.get("/health/live")
    assert res.status_code == 200
    assert res.json()["status"] == "ok"


def test_health_ready_success_or_degraded(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify GET /health/ready returns 200 when database connectivity succeeds."""
    from unittest.mock import MagicMock
    from app.main import app

    app.state.service_readiness = {
        "database": True,
        "redis": True,
        "llm_gateway": True,
        "rag_pipeline": True,
        "explanation_service": True,
        "bug_detection_service": True,
        "test_generation_service": True,
        "code_review_service": True,
        "context_service": True,
        "history_services": True,
        "github_service": True,
    }
    app.state.llm_gateway = object()
    app.state.rag_pipeline = object()

    # Mock DB execution
    mock_session = MagicMock()
    mock_session.__enter__.return_value = mock_session
    monkeypatch.setattr("app.api.v1.health.SessionLocal", lambda: mock_session)

    # Mock Redis ping
    mock_redis = MagicMock()
    mock_redis.ping.return_value = True
    monkeypatch.setattr("app.api.v1.health.get_redis", lambda: mock_redis)

    res = client.get("/health/ready")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] in ("ready", "degraded")
    assert data["database"]["status"] == "healthy"
    assert data["redis"]["status"] == "healthy"
    assert data["llm_gateway"]["status"] == "healthy"
    assert data["rag_pipeline"]["status"] == "healthy"


def test_health_ready_returns_503_on_db_outage(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify GET /health/ready returns 503 and does not leak credentials when DB is down."""
    mock_session = MagicMock()
    mock_session.__enter__.side_effect = Exception(
        "password=super_secret_db_password connection refused"
    )
    monkeypatch.setattr("app.api.v1.health.SessionLocal", lambda: mock_session)

    res = client.get("/health/ready")
    assert res.status_code == 503
    data = res.json()
    assert data["status"] == "not_ready"
    assert data["database"]["status"] == "unhealthy"
    # Ensure sensitive credentials are never leaked
    assert "super_secret_db_password" not in str(data)


def test_modular_initialization_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify failure in one initializer does not prevent others or leave half-valid state."""
    from fastapi import FastAPI
    from app.main import (
        init_llm_gateway,
        init_rag_pipeline,
        init_intelligence_services,
        init_history_services,
    )

    test_app = FastAPI()
    test_app.state.service_readiness = {}

    # Force keys to empty
    monkeypatch.setattr("app.core.config.Settings.all_jina_keys", property(lambda self: []))
    monkeypatch.setattr("app.core.config.Settings.all_groq_keys", property(lambda self: []))

    # LLM Gateway skips gracefully
    ok_llm = init_llm_gateway(test_app)
    assert ok_llm is False
    assert test_app.state.llm_gateway is None
    assert test_app.state.service_readiness["llm_gateway"] is False

    # History services still succeed independently
    ok_hist = init_history_services(test_app)
    assert ok_hist is True
    assert test_app.state.service_readiness["history_services"] is True
    assert test_app.state.explanation_history_service is not None


def test_health_ready_no_jina_key_degraded(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-01: Health readiness reports degraded when retriever has no Jina key."""
    from app.main import app

    app.state.service_readiness = {"database": True, "redis": True, "rag_pipeline": False}
    app.state.llm_gateway = object()
    # RAG pipeline with retriever=None
    mock_pipeline = MagicMock()
    mock_pipeline.retriever = None
    mock_pipeline.llm = app.state.llm_gateway
    app.state.rag_pipeline = mock_pipeline

    mock_session = MagicMock()
    mock_session.__enter__.return_value = mock_session
    monkeypatch.setattr("app.api.v1.health.SessionLocal", lambda: mock_session)

    mock_redis = MagicMock()
    mock_redis.ping.return_value = True
    monkeypatch.setattr("app.api.v1.health.get_redis", lambda: mock_redis)

    res = client.get("/health/ready")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "degraded"
    assert data["rag_pipeline"]["status"] == "degraded"
    assert "retriever unavailable" in data["rag_pipeline"]["message"]


def test_health_ready_no_llm_key_degraded(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-01: Health readiness reports degraded when no LLM gateway is configured."""
    from app.main import app

    app.state.service_readiness = {"database": True, "redis": True, "llm_gateway": False}
    app.state.llm_gateway = None
    mock_pipeline = MagicMock()
    mock_pipeline.retriever = object()
    mock_pipeline.llm = None
    app.state.rag_pipeline = mock_pipeline

    mock_session = MagicMock()
    mock_session.__enter__.return_value = mock_session
    monkeypatch.setattr("app.api.v1.health.SessionLocal", lambda: mock_session)

    mock_redis = MagicMock()
    mock_redis.ping.return_value = True
    monkeypatch.setattr("app.api.v1.health.get_redis", lambda: mock_redis)

    res = client.get("/health/ready")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "degraded"
    assert data["llm_gateway"]["status"] == "degraded"
    assert data["rag_pipeline"]["status"] == "degraded"


def test_health_ready_normal_configuration_ready(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-01: Health readiness reports ready when all dependencies and retriever are available."""
    from app.main import app

    app.state.service_readiness = {
        "database": True,
        "redis": True,
        "llm_gateway": True,
        "rag_pipeline": True,
    }
    llm = object()
    retriever = object()
    app.state.llm_gateway = llm
    mock_pipeline = MagicMock()
    mock_pipeline.retriever = retriever
    mock_pipeline.llm = llm
    app.state.rag_pipeline = mock_pipeline

    mock_session = MagicMock()
    mock_session.__enter__.return_value = mock_session
    monkeypatch.setattr("app.api.v1.health.SessionLocal", lambda: mock_session)

    mock_redis = MagicMock()
    mock_redis.ping.return_value = True
    monkeypatch.setattr("app.api.v1.health.get_redis", lambda: mock_redis)

    res = client.get("/health/ready")
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ready"
    assert data["database"]["status"] == "healthy"
    assert data["redis"]["status"] == "healthy"
    assert data["llm_gateway"]["status"] == "healthy"
    assert data["rag_pipeline"]["status"] == "healthy"


@pytest.mark.asyncio
async def test_rag_pipeline_chat_without_retriever_returns_degraded():
    """F-01: RAGPipeline.chat returns degraded status when retriever is None."""
    import uuid
    from ai.pipeline import RAGPipeline

    pipeline = RAGPipeline(retriever=None)
    assert pipeline.has_retriever is False
    assert pipeline.is_ready is False

    answer = await pipeline.chat(
        question="Where is authentication?",
        repository_id=uuid.uuid4(),
        history=[],
    )
    assert answer.status == "retrieval_degraded"
    assert "no retriever is configured" in answer.answer
    assert answer.confidence == "low"
    assert answer.sources == []


@pytest.mark.asyncio
async def test_health_ready_hybrid_retriever_missing_vector_degraded(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from ai.retrieval.hybrid import HybridRetriever
    from fastapi import FastAPI, Response

    import app.api.v1.health as health_mod

    class _FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, *args, **kwargs):
            res = MagicMock()
            res.scalar.return_value = 0
            return res

    fake_redis = MagicMock()
    fake_redis.ping.return_value = True
    fake_redis.llen.return_value = 0
    fake_redis.scan.return_value = (0, [])
    fake_redis.keys.return_value = []

    monkeypatch.setattr(health_mod, "SessionLocal", lambda: _FakeSession())
    monkeypatch.setattr(health_mod, "get_redis", lambda: fake_redis)

    app = FastAPI()
    app.state.llm_gateway = SimpleNamespace(provider=SimpleNamespace(provider_name="groq"))
    app.state.rag_pipeline = SimpleNamespace(
        retriever=HybridRetriever(vector_retriever=None, lexical_retriever=object()),
        llm=object(),
    )

    result = await health_mod.health_readiness(SimpleNamespace(app=app), Response())
    assert result.rag_pipeline.status == "degraded"
    assert "vector retriever" in result.rag_pipeline.message.lower()
    assert result.status == "degraded"


@pytest.mark.asyncio
async def test_health_readiness_offloads_redis_metrics_off_event_loop(monkeypatch):
    """BUG-14: health_readiness must not execute blocking sync Redis scan_iter/get/llen on the event loop."""
    from types import SimpleNamespace
    from fastapi import FastAPI, Response
    import threading
    import app.api.v1.health as health_mod

    main_thread_id = threading.get_ident()
    redis_threads: list[int] = []

    class _FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, *args, **kwargs):
            res = MagicMock()
            res.scalar.return_value = 0
            return res

    class _ThreadRecordingRedis:
        def ping(self):
            return True

        def scan_iter(self, *args, **kwargs):
            redis_threads.append(threading.get_ident())
            return iter([])

        def llen(self, *args, **kwargs):
            redis_threads.append(threading.get_ident())
            return 0

    monkeypatch.setattr(health_mod, "SessionLocal", lambda: _FakeSession())
    monkeypatch.setattr(health_mod, "get_redis", lambda: _ThreadRecordingRedis())

    app = FastAPI()
    result = await health_mod.health_readiness(SimpleNamespace(app=app), Response())
    assert result.operations.queue_depth == 0
    assert redis_threads and all(tid != main_thread_id for tid in redis_threads)

