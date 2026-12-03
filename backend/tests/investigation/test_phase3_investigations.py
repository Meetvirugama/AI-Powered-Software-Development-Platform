"""Phase 3 tests: durable investigation queue, checkpoint resume, SSE fallback, quotas & API."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock
import uuid

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.core.database import Base
from app.core.rate_limit import _rules
from app.models.bug_investigation import BugHypothesis, BugInvestigation
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.user import User, UserRole
from app.repositories.investigation_repository import InvestigationRepository
from app.services.investigation.events import stream_investigation_sse
from app.services.investigation.models import StageResult, StageStatus
from app.services.investigation.orchestrator import (
    ClaimedJob,
    InvestigationOrchestrator,
    RetryableStageError,
)
from app.services.investigation.queue import claim_next, heartbeat, schedule_retry


def _make_isolated_session_factory(tmp_path: Path):
    db_url = f"sqlite:///{tmp_path / 'inv_phase3.db'}"
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    if db_url.startswith("sqlite"):
        for table in Base.metadata.tables.values():
            to_drop = [
                idx
                for idx in table.indexes
                if any(
                    "to_tsvector" in str(getattr(expr, "text", expr))
                    or idx.dialect_options.get("postgresql", {}).get("using") in ("hnsw", "gin")
                    for expr in idx.expressions
                )
            ]
            for idx in to_drop:
                table.indexes.remove(idx)
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _seed_user_and_repo(session, *, role: UserRole = UserRole.DEVELOPER) -> tuple[User, Repository]:
    user = User(
        id=uuid.uuid4(),
        github_id=f"gh-{uuid.uuid4().hex[:8]}",
        login=f"user-{uuid.uuid4().hex[:6]}",
        email=f"u-{uuid.uuid4().hex[:6]}@example.com",
        role=role,
    )
    session.add(user)
    session.flush()
    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id=f"inst-{uuid.uuid4().hex[:8]}",
        account_login=user.login,
        permissions={"contents": "read"},
    )
    session.add(inst)
    session.flush()
    repo = Repository(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id=inst.id,
        github_repo_id=f"repo-{uuid.uuid4().hex[:8]}",
        owner=user.login,
        name="demo-repo",
        default_branch="main",
        active_commit_sha="deadbeef1234",
        sync_status=SyncStatus.SYNCED,
    )
    session.add(repo)
    session.commit()
    return user, repo


@pytest.mark.asyncio
async def test_orchestrator_checkpoint_resume_without_duplicates(tmp_path: Path):
    """T16: worker stopped/failed mid-run resumes at remaining stages without duplicating hypotheses."""
    engine, factory = _make_isolated_session_factory(tmp_path)
    try:
        with factory() as s:
            user, repo = _seed_user_and_repo(s)
            inv_repo = InvestigationRepository(s)
            inv, created = inv_repo.create_or_get_existing(
                repository_id=repo.id,
                user_id=user.id,
                mode="offline",
                scope={"kind": "repository"},
                base_revision=None,
                head_revision="abc123",
                policy={"mode": "offline", "stages": ["recon", "static", "report"], "token_budget": 0},
            )
            assert created is True
            inv_id = inv.id

        calls: list[str] = []

        async def _recon(ctx, policy):
            calls.append("recon")
            return StageResult(status=StageStatus.SUCCEEDED, output={"files": 1})

        async def _static(ctx, policy):
            calls.append("static")
            with ctx.session_factory() as s:
                InvestigationRepository(s).upsert_hypothesis_from_finding(
                    investigation_id=ctx.investigation_id,
                    repository_id=ctx.repository_id,
                    raw={
                        "rule_id": "SQLI-1",
                        "category": "security",
                        "severity": "HIGH",
                        "title": "Unsanitized SQL query",
                        "file_path": "app/db.py",
                        "start_line": 12,
                        "end_line": 12,
                    },
                )
            # Simulate lost lease before completion on first worker only
            if calls.count("static") == 1:
                with ctx.session_factory() as s:
                    row = s.get(BugInvestigation, ctx.investigation_id)
                    row.lease_owner = "other-worker"
                    s.commit()
            return StageResult(status=StageStatus.SUCCEEDED, output={"candidates": 1})

        async def _report(ctx, policy):
            calls.append("report")
            return StageResult(status=StageStatus.SUCCEEDED, output={"hypotheses": 1})

        with factory() as s:
            claimed = claim_next(s, "worker-1", lease_s=120)
            assert claimed is not None

        events = MagicMock()
        for m in ("status_changed", "stage_started", "stage_completed", "done"):
            async def _noop(*a, **kw):
                return None
            setattr(events, m, _noop)

        orch1 = InvestigationOrchestrator(
            session_factory=factory,
            stages={"recon": _recon, "static": _static, "report": _report},
            events=events,
        )
        res1 = await orch1.run(ClaimedJob(investigation_id=inv_id, worker_id="worker-1"))
        assert res1 == "LEASE_LOST"
        assert calls == ["recon", "static"]

        # Second worker claims expired/reclaimed job & completes cleanly from `static`/`report`
        with factory() as s:
            row = s.get(BugInvestigation, inv_id)
            row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=10)
            s.commit()
            reclaimed = claim_next(s, "worker-2", lease_s=120)
            assert reclaimed is not None

        orch2 = InvestigationOrchestrator(
            session_factory=factory,
            stages={"recon": _recon, "static": _static, "report": _report},
            events=events,
        )
        res2 = await orch2.run(ClaimedJob(investigation_id=inv_id, worker_id="worker-2"))
        assert res2 == "COMPLETED"
        assert calls == ["recon", "static", "static", "report"]

        with factory() as s:
            hyps = list(s.scalars(select(BugHypothesis).where(BugHypothesis.investigation_id == inv_id)).all())
            assert len(hyps) == 1  # idempotent upsert: zero duplicate hypotheses
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_retry_backoff_and_dead_letter_and_operational_error(tmp_path: Path):
    """T21 & T23: OperationalError on stage write triggers RETRY; attempts>=max_attempts -> DEAD_LETTER + admin requeue."""
    engine, factory = _make_isolated_session_factory(tmp_path)
    try:
        with factory() as s:
            user, repo = _seed_user_and_repo(s)
            inv_repo = InvestigationRepository(s)
            inv, _ = inv_repo.create_or_get_existing(
                repository_id=repo.id,
                user_id=user.id,
                mode="offline",
                scope={"kind": "repository"},
                base_revision=None,
                head_revision="rev1",
                policy={"mode": "offline", "stages": ["recon"], "token_budget": 0},
                max_attempts=2,
            )
            inv_id = inv.id
            claimed = claim_next(s, "w1", lease_s=120)
            assert claimed is not None and claimed.attempts == 1

        # Trigger T21: patch complete_stage to raise OperationalError
        orig_complete = InvestigationRepository.complete_stage

        def _boom(*args, **kwargs):
            raise OperationalError("stmt", {}, Exception("db connection dropped"))

        InvestigationRepository.complete_stage = _boom  # type: ignore[method-assign]
        try:
            async def _recon(ctx, policy):
                return StageResult(status=StageStatus.SUCCEEDED)

            events = MagicMock()
            async def _noop(*a, **kw):
                return None
            for m in ("status_changed", "stage_started", "stage_completed", "done"):
                setattr(events, m, _noop)

            orch = InvestigationOrchestrator(session_factory=factory, stages={"recon": _recon}, events=events)
            state = await orch.run(ClaimedJob(investigation_id=inv_id, worker_id="w1"))
            assert state == "RETRY"
        finally:
            InvestigationRepository.complete_stage = orig_complete  # type: ignore[method-assign]

        with factory() as s:
            inv_after_op = s.get(BugInvestigation, inv_id)
            assert inv_after_op is not None
            assert "db connection dropped" in (inv_after_op.error_message or "")

        # Attempt 2 reaches max_attempts -> schedule_retry sends to DEAD_LETTER -> admin requeue restores QUEUED
        with factory() as s:
            inv = s.get(BugInvestigation, inv_id)
            inv.available_at = datetime.now(timezone.utc) - timedelta(seconds=5)
            s.commit()
            c2 = claim_next(s, "w1", lease_s=120)
            assert c2 is not None and c2.attempts == 2
            final_state = schedule_retry(s, inv_id, error_message="persistent error")
            assert final_state == "DEAD_LETTER"

            requeued = InvestigationRepository(s).requeue_dead_letter(inv_id)
            assert requeued.status == "QUEUED"
            assert requeued.attempts == 0
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_retryable_stage_error_schedules_retry_with_redacted_reason(tmp_path: Path):
    """RetryableStageError schedules RETRY, redacts secrets in DB & SSE reason, and clears lease."""
    engine, factory = _make_isolated_session_factory(tmp_path)
    try:
        with factory() as s:
            user, repo = _seed_user_and_repo(s)
            inv_repo = InvestigationRepository(s)
            inv, _ = inv_repo.create_or_get_existing(
                repository_id=repo.id,
                user_id=user.id,
                mode="offline",
                scope={"kind": "repository"},
                base_revision=None,
                head_revision="rev-retry-stage",
                policy={"mode": "offline", "stages": ["recon"], "token_budget": 0},
                max_attempts=3,
            )
            inv_id = inv.id
            claimed = claim_next(s, "w-retry", lease_s=120)
            assert claimed is not None

        secret_token = "dummy_secret_token_123"

        async def _flaky_stage(ctx, policy):
            raise RetryableStageError(f"upstream failed Authorization: Bearer {secret_token}")

        status_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
        events = MagicMock()

        async def _noop(*a, **kw):
            return None

        async def _capture_status(*a, **kw):
            status_calls.append((a, kw))

        events.stage_started = _noop
        events.stage_completed = _noop
        events.done = _noop
        events.status_changed = _capture_status

        orch = InvestigationOrchestrator(session_factory=factory, stages={"recon": _flaky_stage}, events=events)
        state = await orch.run(ClaimedJob(investigation_id=inv_id, worker_id="w-retry"))

        assert state == "RETRY"
        assert len(status_calls) == 1
        _, status_kw = status_calls[0]
        event_reason = str(status_kw.get("reason") or "")
        assert secret_token not in event_reason
        assert "upstream failed" in event_reason

        with factory() as s:
            row = s.get(BugInvestigation, inv_id)
            assert row is not None
            assert row.status == "RETRY"
            assert row.lease_owner is None
            assert secret_token not in (row.error_message or "")
            assert "upstream failed" in (row.error_message or "")
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_sse_falls_back_to_postgres_when_redis_fails():
    """T20: stream_investigation_sse streams DB stages and done event even if Redis broker raises."""
    broken_broker = MagicMock()

    async def _fail_read(*args, **kwargs):
        raise RuntimeError("Redis connection refused")

    broken_broker.read_batch = _fail_read
    inv_id = uuid.uuid4()
    states = [
        {"status": "RUNNING", "stages": [{"stage": "recon", "iteration": 0, "status": "SUCCEEDED"}], "counts": {}},
        {"status": "COMPLETED", "stages": [{"stage": "recon", "iteration": 0, "status": "SUCCEEDED"}], "counts": {"LIKELY": 1}},
    ]

    async def _load_state(_id):
        return states.pop(0) if states else {"status": "COMPLETED", "stages": [], "counts": {}}

    chunks = []
    async for chunk in stream_investigation_sse(
        investigation_id=inv_id,
        user_id=uuid.uuid4(),
        load_state_fn=_load_state,
        broker=broken_broker,
    ):
        chunks.append(chunk)

    joined = "".join(chunks)
    assert "event: stage" in joined
    assert "event: done" in joined
    assert "COMPLETED" in joined


def test_investigation_api_endpoints_idempotency_dedup_cancel_and_flags(
    client, db_session, test_user, monkeypatch
):
    """T17, T18, T19 plus 503 disabled flag, 429 quota, and 24h resume check (409)."""
    from app.core.security import create_access_token

    monkeypatch.setenv("JWT_SECRET", "0123456789abcdef0123456789abcdef")
    get_settings.cache_clear()
    test_user.role = UserRole.DEVELOPER
    db_session.flush()
    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=test_user.id,
        installation_id="inst-api",
        account_login=test_user.login,
        permissions={"contents": "read"},
    )
    db_session.add(inst)
    db_session.flush()
    repo = Repository(
        id=uuid.uuid4(),
        user_id=test_user.id,
        installation_id=inst.id,
        github_repo_id="repo-api",
        owner=test_user.login,
        name="api-repo",
        default_branch="main",
        active_commit_sha="rev-api-1",
        sync_status=SyncStatus.SYNCED,
    )
    db_session.add(repo)
    db_session.commit()

    token, _ = create_access_token(user_id=str(test_user.id))
    headers = {"Authorization": f"Bearer {token}"}

    # 1. Feature flag disabled -> 503
    monkeypatch.setenv("INVESTIGATIONS_ENABLED", "false")
    get_settings.cache_clear()
    r_disabled = client.post(
        f"/api/v1/repositories/{repo.id}/bug-investigations",
        json={"mode": "offline", "scope": {"kind": "repository"}},
        headers=headers,
    )
    assert r_disabled.status_code == 503

    # 2. Enabled -> T17 Idempotency-Key returns 202 then 200 with same id
    monkeypatch.setenv("INVESTIGATIONS_ENABLED", "true")
    get_settings.cache_clear()
    monkeypatch.setattr("app.services.investigation.service.wake_workers_nonblocking", lambda: None)

    r1 = client.post(
        f"/api/v1/repositories/{repo.id}/bug-investigations",
        json={"mode": "offline", "scope": {"kind": "repository"}},
        headers={**headers, "Idempotency-Key": "idem-key-1"},
    )
    assert r1.status_code == 202
    inv_id = r1.json()["investigation_id"]

    r2 = client.post(
        f"/api/v1/repositories/{repo.id}/bug-investigations",
        json={"mode": "offline", "scope": {"kind": "repository"}},
        headers={**headers, "Idempotency-Key": "idem-key-1"},
    )
    assert r2.status_code == 200
    assert r2.json()["investigation_id"] == inv_id

    # 3. T18 active-scope deduplication without Idempotency-Key
    r3 = client.post(
        f"/api/v1/repositories/{repo.id}/bug-investigations",
        json={"mode": "offline", "scope": {"kind": "repository"}},
        headers=headers,
    )
    assert r3.status_code == 200
    assert r3.json()["investigation_id"] == inv_id

    # 4. T19 cancel QUEUED investigation -> CANCELLED, status endpoint reflects CANCELLED
    r_cancel = client.post(f"/api/v1/bug-investigations/{inv_id}/cancel", headers=headers)
    assert r_cancel.status_code == 202
    assert r_cancel.json()["status"] == "CANCELLED"

    r_status = client.get(f"/api/v1/bug-investigations/{inv_id}", headers=headers)
    assert r_status.status_code == 200
    assert r_status.json()["status"] == "CANCELLED"

    # 5. Resume works within 24h; returns 409 once older than 24h
    inv_row = db_session.get(BugInvestigation, uuid.UUID(inv_id))
    inv_row.finished_at = datetime.now(timezone.utc) - timedelta(hours=25)
    db_session.commit()
    r_old_resume = client.post(f"/api/v1/bug-investigations/{inv_id}/resume", headers=headers)
    assert r_old_resume.status_code == 409

    # 6. Daily run quota exhausted -> 429
    monkeypatch.setenv("INVESTIGATION_USER_DAILY_RUNS", "1")
    get_settings.cache_clear()
    r_quota = client.post(
        f"/api/v1/repositories/{repo.id}/bug-investigations",
        json={"mode": "hybrid", "scope": {"kind": "repository"}},
        headers=headers,
    )
    assert r_quota.status_code == 429
    get_settings.cache_clear()


def test_investigation_rate_limit_rules_and_heartbeat_and_worker_config():
    rule_names = {r.name for r in _rules("/api/v1")}
    assert "repo_bug_investigations" in rule_names
    assert "bug_investigation_actions" in rule_names
    assert "bug_investigation_reads" in rule_names
    assert callable(heartbeat)
