"""Regression tests for SYNC-001, SYNC-002, and SYNC-015 health & observability."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import Settings
from app.core.database import Base
from app.main import app
from app.models.sync_job import SyncJob, SyncJobStage, SyncJobStatus
from app.workers.sync_worker import _worker_heartbeat_loop


def test_settings_app_commit_sha_env_and_marker_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("APP_COMMIT_SHA", raising=False)
    monkeypatch.delenv("GITHUB_SHA", raising=False)

    # 1. Explicit env APP_COMMIT_SHA takes precedence
    monkeypatch.setenv("APP_COMMIT_SHA", "deadbeef1234")
    s_env = Settings(_env_file=None, app_env="testing")
    assert s_env.app_commit_sha == "deadbeef1234"

    # 2. Marker file .commit_sha in cwd fallback when env vars unset
    monkeypatch.delenv("APP_COMMIT_SHA", raising=False)
    marker = tmp_path / ".commit_sha"
    marker.write_text("cafebabe5678\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    s_file = Settings(_env_file=None, app_env="testing")
    assert s_file.app_commit_sha == "cafebabe5678"


def test_deploy_workflow_configures_commit_sha_and_embedded_worker() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    wf_path = repo_root / ".github" / "workflows" / "main_ai-powered-dev-platform-api.yml"
    content = wf_path.read_text(encoding="utf-8")

    assert ".commit_sha" in content
    assert "APP_COMMIT_SHA" in content
    assert "DISABLE_EMBEDDED_SYNC_WORKER" in content
    assert "DISABLE_EMBEDDED_SYNC_WORKER=false" in content
    # Must preserve single App Service & secure sandbox backend
    assert "SANDBOX_BACKEND=container" in content
    assert "ai-powered-dev-platform-worker" not in content


@pytest.mark.asyncio
async def test_worker_heartbeat_loop_includes_commit_sha_and_active_job_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APP_COMMIT_SHA", "sha-worker-hb-1")
    from app.core.config import get_settings

    get_settings.cache_clear()
    try:
        mock_redis = MagicMock()
        mock_redis.set = AsyncMock()
        mock_redis.delete = AsyncMock()
        stop_event = asyncio.Event()

        state = {
            "state": "processing",
            "current_job_id": "job-123",
            "current_repo_id": "repo-456",
            "stage": "INDEXING",
            "job_started_at": 1700000000.0,
        }

        hb_task = asyncio.create_task(
            _worker_heartbeat_loop(
                redis=mock_redis,
                worker_id="sync-worker-hb-test",
                stop_event=stop_event,
                interval=0.01,
                ttl=30,
                state_provider=lambda: dict(state),
            )
        )
        await asyncio.sleep(0.03)
        stop_event.set()
        await hb_task

        payload = json.loads(mock_redis.set.call_args_list[0][0][1])
        assert payload["commit_sha"] == "sha-worker-hb-1"
        assert payload["state"] == "processing"
        assert payload["current_job_id"] == "job-123"
        assert payload["current_repo_id"] == "repo-456"
        assert payload["stage"] == "INDEXING"
        assert payload["job_started_at"] == 1700000000.0
    finally:
        monkeypatch.delenv("APP_COMMIT_SHA", raising=False)
        get_settings.cache_clear()


def _make_sqlite_session_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for table in Base.metadata.tables.values():
        pg_indexes = [
            idx
            for idx in list(table.indexes)
            if any(
                "to_tsvector" in str(getattr(expr, "text", expr))
                or idx.dialect_options.get("postgresql", {}).get("using") in ("hnsw", "gin")
                for expr in idx.expressions
            )
        ]
        for idx in pg_indexes:
            table.indexes.remove(idx)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False), engine


def test_health_live_and_ready_expose_worker_progress_and_queue_depths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_factory, engine = _make_sqlite_session_factory()
    try:
        job_id = uuid.uuid4()
        repo_id = uuid.uuid4()
        user_id = uuid.uuid4()
        started_at = datetime.now(timezone.utc) - timedelta(seconds=25)
        with session_factory() as db:
            db.add(
                SyncJob(
                    id=job_id,
                    repository_id=repo_id,
                    user_id=user_id,
                    status=SyncJobStatus.RUNNING,
                    stage=SyncJobStage.INDEXING.value,
                    started_at=started_at,
                )
            )
            db.commit()

        now = time.time()
        hb_payload = json.dumps(
            {
                "worker_id": "sync-worker-abc",
                "commit_sha": "sha-release-999",
                "state": "processing",
                "last_heartbeat": now - 2.0,
                "current_job_id": str(job_id),
                "stage": "INDEXING",
                "job_started_at": now - 25.0,
            }
        )

        mock_redis = MagicMock()
        mock_redis.ping.return_value = True
        mock_redis.keys.return_value = ["worker:heartbeat:sync-worker-abc"]
        mock_redis.get.return_value = hb_payload
        mock_redis.llen.side_effect = lambda name: {
            "sync_jobs": 4,
            "sync_jobs:processing": 1,
            "sync_jobs:dead_letter": 2,
        }.get(name, 0)

        test_settings = Settings(
            _env_file=None,
            app_env="testing",
            app_commit_sha="sha-release-999",
            sandbox_backend="local",
            sync_worker_lease_ttl_seconds=60,
            sync_job_timeout_seconds=600,
        )

        app.state.service_readiness = {"llm_gateway": True, "rag_pipeline": True}
        app.state.llm_gateway = object()
        mock_pipe = MagicMock()
        mock_pipe.retriever = object()
        mock_pipe.llm = app.state.llm_gateway
        app.state.rag_pipeline = mock_pipe

        monkeypatch.setattr("app.api.v1.health.SessionLocal", session_factory)
        monkeypatch.setattr("app.api.v1.health.get_redis", lambda: mock_redis)
        monkeypatch.setattr("app.api.v1.health.get_settings", lambda: test_settings)

        client = TestClient(app)
        live_res = client.get("/api/v1/health/live")
        assert live_res.status_code == 200
        live_data = live_res.json()
        assert live_data["status"] == "ok"
        assert live_data["commit_sha"] == "sha-release-999"

        ready_res = client.get("/api/v1/health/ready")
        assert ready_res.status_code == 200
        ops = ready_res.json()["operations"]
        assert ops["app_commit_sha"] == "sha-release-999"
        assert ops["worker_liveness_ok"] is True
        assert ops["worker_progress_ok"] is True
        assert ops["worker_versions"] == ["sha-release-999"]
        assert ops["queue_depth"] == 4
        assert ops["processing_depth"] == 1
        assert ops["dead_letter_depth"] == 2
        assert ops["oldest_running_job_age_s"] >= 20.0
        assert len(ops["active_workers"]) == 1
        assert ops["active_workers"][0]["current_job_id"] == str(job_id)
        assert ops["active_workers"][0]["stage"] == "INDEXING"
        assert ops["active_workers"][0]["job_age_s"] >= 20.0
    finally:
        engine.dispose()


def test_health_ready_distinguishes_liveness_from_stalled_progress_and_checks_scanners_honestly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_factory, engine = _make_sqlite_session_factory()
    try:
        mock_redis = MagicMock()
        mock_redis.ping.return_value = True
        mock_redis.keys.return_value = []  # No active worker heartbeat
        mock_redis.llen.side_effect = lambda name: {
            "sync_jobs": 3,  # Backlog sitting unprocessed!
            "sync_jobs:processing": 0,
            "sync_jobs:dead_letter": 0,
        }.get(name, 0)

        prod_like_settings = Settings(
            _env_file=None,
            app_env="testing",
            app_commit_sha="sha-stalled",
            sandbox_backend="container",
        )

        app.state.service_readiness = {"llm_gateway": True, "rag_pipeline": True}
        app.state.llm_gateway = object()
        mock_pipe = MagicMock()
        mock_pipe.retriever = object()
        mock_pipe.llm = app.state.llm_gateway
        app.state.rag_pipeline = mock_pipe

        monkeypatch.setattr("app.api.v1.health.SessionLocal", session_factory)
        monkeypatch.setattr("app.api.v1.health.get_redis", lambda: mock_redis)
        monkeypatch.setattr("app.api.v1.health.get_settings", lambda: prod_like_settings)
        # Simulate ruff & bandit absent from PATH and failing -m runtime probe (even if package specs exist),
        # semgrep/gitleaks absent, docker absent -> honest all-False scanner availability
        monkeypatch.setattr("app.api.v1.health.shutil.which", lambda cmd: None)
        monkeypatch.setattr(
            "app.api.v1.health.subprocess.run",
            lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not executable"),
        )
        monkeypatch.setattr("app.api.v1.health.container_runtime_available", lambda: False)

        client = TestClient(app)
        res = client.get("/api/v1/health/ready")
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "degraded"
        ops = data["operations"]
        assert ops["worker_liveness_ok"] is False
        assert ops["worker_progress_ok"] is False
        assert ops["sandbox_backend_ok"] is False
        assert ops["scanner_availability"] == {
            "ruff": False,
            "bandit": False,
            "semgrep": False,
            "gitleaks": False,
        }

        # Also verify orphaned processing jobs without a live worker mark worker_progress_ok=False
        # and verify scan_iter is preferred when provided by Redis client.
        mock_redis.scan_iter.return_value = iter([])
        mock_redis.llen.side_effect = lambda name: {
            "sync_jobs": 0,
            "sync_jobs:processing": 1,
            "sync_jobs:dead_letter": 0,
        }.get(name, 0)
        res_orphan = client.get("/api/v1/health/ready")
        assert res_orphan.status_code == 200
        ops_orphan = res_orphan.json()["operations"]
        assert ops_orphan["worker_liveness_ok"] is False
        assert ops_orphan["worker_progress_ok"] is False
        mock_redis.scan_iter.assert_called()
    finally:
        engine.dispose()
