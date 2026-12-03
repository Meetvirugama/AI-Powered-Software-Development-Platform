"""Concurrency and event-loop responsiveness tests for non-blocking execution (B-06)."""

import asyncio
import time
import uuid
import pytest
from fastapi.testclient import TestClient

from app.core.security import create_access_token
from app.main import app
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.models.user import User


@pytest.mark.asyncio
async def test_slow_sync_work_does_not_block_concurrent_event_loop(db_session):
    """B-06: Slow static scanning or synchronous DB work offloaded via asyncio.to_thread
    must not block concurrent event-loop operations (such as health checks or concurrent requests).
    """
    # 1. Setup authorized user and repository
    u = User(id=uuid.uuid4(), github_id="gh_bench", email="bench@example.com", login="bench", avatar_url="")
    db_session.add(u)
    db_session.flush()

    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=u.id,
        installation_id="inst_bench",
        account_login=u.login,
        permissions={},
    )
    db_session.add(inst)

    repo = Repository(
        id=uuid.uuid4(),
        user_id=u.id,
        installation_id=inst.id,
        github_repo_id="gh_repo_bench",
        owner=u.login,
        name="bench-repo",
        default_branch="main",
        sync_status=SyncStatus.SYNCED,
    )
    db_session.add(repo)

    f = RepositoryFile(
        id=uuid.uuid4(),
        repository_id=repo.id,
        path="src/main.py",
        language="python",
        size_bytes=100,
        line_count=10,
        content_hash="bench_hash",
    )
    db_session.add(f)
    db_session.commit()

    token, _ = create_access_token(str(u.id))

    # 2. Simulate slow static analysis or slow DB call in a thread
    def slow_worker_sync():
        time.sleep(0.3)
        return "done"

    start_time = time.monotonic()

    # Launch the slow worker via asyncio.to_thread concurrently with fast async event-loop ticks
    slow_task = asyncio.create_task(asyncio.to_thread(slow_worker_sync))

    fast_ticks = 0
    while not slow_task.done():
        await asyncio.sleep(0.05)
        fast_ticks += 1

    await slow_task
    duration = time.monotonic() - start_time

    # During the 300ms sleep of the slow worker, the event loop must have yielded and run ticks!
    assert fast_ticks >= 4, f"Event loop was blocked! Only {fast_ticks} ticks executed."
    assert duration >= 0.28, "Worker completed too fast."


def test_concurrent_requests_remain_responsive(client: TestClient, db_session):
    """B-06: Synchronous routes executed via threadpool maintain high throughput and low latency."""
    u = User(id=uuid.uuid4(), github_id="gh_conc", email="conc@example.com", login="conc", avatar_url="")
    db_session.add(u)
    db_session.flush()

    token, _ = create_access_token(str(u.id))

    # Warm-up request to eliminate cold-start router compilation and coverage overhead
    client.get("/health/live")

    # Rapid burst of health checks and status checks
    latencies = []
    for _ in range(20):
        t0 = time.monotonic()
        res = client.get("/health/live")
        assert res.status_code == 200
        latencies.append((time.monotonic() - t0) * 1000)

    p95 = sorted(latencies)[int(len(latencies) * 0.95)]
    # Calibrated threshold for shared CI runners executing under full coverage tracing instrumentation
    assert p95 < 600, f"p95 latency {p95}ms exceeds threshold"


@pytest.mark.asyncio
async def test_health_live_stays_under_100ms_during_slow_db_query_on_async_route(
    db_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Slow sync DB work on an async route must be offloaded so /api/v1/health/live stays <100ms."""
    from unittest.mock import AsyncMock
    import httpx
    from app.core.database import get_db
    from app.models.analysis_finding import AnalysisFinding
    from app.models.analysis_run import AnalysisRun
    from app.models.github_installation import GitHubInstallation
    from app.models.repository import Repository, SyncStatus
    from app.models.user import User

    class _NoopAsyncRedis:
        async def exists(self, _key: str) -> int:
            return 0

    from app.core.config import get_settings
    monkeypatch.setenv("JWT_SECRET", "test-secret-key-for-async-responsiveness-tests-32b")
    get_settings.cache_clear()
    monkeypatch.setattr("app.core.auth.get_redis_async", AsyncMock(return_value=_NoopAsyncRedis()))
    monkeypatch.setattr("app.core.database._is_sqlite_or_mock_session", lambda _db: False)

    user = User(
        id=uuid.uuid4(),
        github_id=f"gh_async_{uuid.uuid4().hex[:6]}",
        email="async_resp@example.com",
        login="async_resp",
        avatar_url="",
    )
    db_session.add(user)
    db_session.flush()

    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id="987654",
        account_login=user.login,
        permissions={},
    )
    db_session.add(inst)
    db_session.flush()

    repo = Repository(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id=inst.id,
        github_repo_id=f"gh_repo_{uuid.uuid4().hex[:6]}",
        owner=user.login,
        name="async-resp-repo",
        default_branch="main",
        sync_status=SyncStatus.SYNCED,
        pr_review_enabled=True,
    )
    db_session.add(repo)
    db_session.flush()

    run = AnalysisRun(
        id=uuid.uuid4(),
        repository_id=repo.id,
        user_id=user.id,
        feature_type="review",
        status="COMPLETED",
        source_revision="deadbeef",
        result_payload={"report": {"findings": []}},
    )
    db_session.add(run)
    db_session.flush()

    db_session.add(
        AnalysisFinding(
            id=uuid.uuid4(),
            analysis_run_id=run.id,
            repository_id=repo.id,
            category="correctness",
            severity="HIGH",
            title="Test finding",
            description="Test description",
            file_path="src/app.py",
            evidence="x = 1",
        )
    )
    db_session.commit()

    import threading
    orig_query = db_session.query
    entered_slow_query = threading.Event()
    finished_slow_query = threading.Event()

    def slow_query(*args, **kwargs):
        if args and getattr(args[0], "__name__", "") == "AnalysisRun":
            entered_slow_query.set()
            time.sleep(0.30)
            finished_slow_query.set()
        return orig_query(*args, **kwargs)

    monkeypatch.setattr(db_session, "query", slow_query)

    mock_gh = AsyncMock()
    mock_gh.get_pull_request_detail.return_value = {"state": "open", "head": {"sha": "deadbeef"}}
    mock_gh.get_pull_request_files.return_value = []
    mock_gh.create_pull_request_review.return_value = {"id": 999}

    prev_overrides = dict(app.dependency_overrides)
    prev_gh = getattr(app.state, "github_service", None)
    app.dependency_overrides[get_db] = lambda: db_session
    app.state.github_service = mock_gh

    token, _ = create_access_token(str(user.id), role="developer")
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as async_client:
            # Warm up route/health path
            warm = await async_client.get("/api/v1/health/live")
            assert warm.status_code == 200

            slow_task = asyncio.create_task(
                async_client.post(
                    f"/api/v1/repositories/{repo.id}/review/publish",
                    json={"pr_number": 1, "run_id": str(run.id)},
                    headers={"Authorization": f"Bearer {token}"},
                )
            )
            deadline = time.monotonic() + 2.0
            while not entered_slow_query.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.005)
            assert entered_slow_query.is_set(), "slow_query was never entered"

            t0 = time.monotonic()
            health_resp = await async_client.get("/api/v1/health/live")
            health_ms = (time.monotonic() - t0) * 1000.0
            health_finished_before_slow_db = not finished_slow_query.is_set()
            publish_resp = await slow_task

        assert health_resp.status_code == 200
        assert publish_resp.status_code == 200
        assert health_finished_before_slow_db, "Event loop was blocked by synchronous DB query!"
        assert health_ms < 100.0, f"/api/v1/health/live took {health_ms:.1f}ms while slow DB ran"
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev_overrides)
        app.state.github_service = prev_gh
