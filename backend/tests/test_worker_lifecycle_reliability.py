"""Regression tests for M3 embedded worker lifecycle, queue reliability, and request_sync atomicity.

Covers:
- SYNC-006: asyncio.CancelledError propagation + DB state update + lease-expiry reclaim <= 2x lease TTL
- SYNC-007: Lock-before-claim, atomic conditional DB claim, terminal/superseded rejection, retry reset, startup dedupe
- SYNC-008: request_sync atomic commit before enqueue, 503 compensation, 2-arg queue double compatibility
- SYNC-003/SYNC-004: live persisted chunk check in idempotency guard & M1 embedding config wiring
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import Settings
from app.core.database import Base
from app.core.errors import APIError
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.models.sync_job import SyncJob, SyncJobStage, SyncJobStatus
from app.models.user import User
from app.repositories.repository_repository import RepositoryRepository
from app.services import sync_worker
from app.services.repository_sync import RepositorySyncService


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
    return engine, sessionmaker(bind=engine, autoflush=False, autocommit=False)


def _seed_entities(db, *, sync_status: SyncStatus = SyncStatus.NOT_SYNCED, last_sha: str | None = None):
    uid = uuid.uuid4().hex[:8]
    user = User(
        id=uuid.uuid4(),
        github_id=f"gh_{uid}",
        login=f"user_{uid}",
        email=f"user_{uid}@example.com",
    )
    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id=str(uuid.uuid4().int % 10_000_000),
        account_login=user.login,
    )
    repo = Repository(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id=inst.id,
        github_repo_id=f"repo_{uid}",
        owner=user.login,
        name=f"repo-{uid}",
        default_branch="main",
        sync_status=sync_status,
        last_indexed_commit_sha=last_sha,
    )
    db.add_all([user, inst, repo])
    db.commit()
    return user, inst, repo


class FakeAsyncRedis:
    """Minimal in-memory async Redis supporting lists, leases, locks, and pub/sub."""

    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}
        self.published: list[tuple[str, str]] = []

    async def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def delete(self, *keys: str) -> int:
        deleted = 0
        for k in keys:
            if k in self.kv:
                del self.kv[k]
                deleted += 1
        return deleted

    async def expire(self, key: str, ttl: int) -> bool:
        return key in self.kv

    async def eval(self, script: str, numkeys: int, *keys_and_args: str) -> int:
        key = keys_and_args[0]
        owner = keys_and_args[1]
        if "del" in script:
            if self.kv.get(key) == owner:
                del self.kv[key]
                return 1
            return 0
        return 1 if self.kv.get(key) == owner else 0

    async def rpush(self, name: str, value: str) -> int:
        self.lists.setdefault(name, []).append(value)
        return len(self.lists[name])

    async def lpush(self, name: str, value: str) -> int:
        self.lists.setdefault(name, []).insert(0, value)
        return len(self.lists[name])

    async def lrange(self, name: str, start: int, end: int) -> list[str]:
        items = self.lists.get(name, [])
        if end == -1:
            return list(items[start:])
        return list(items[start : end + 1])

    async def lrem(self, name: str, count: int, value: str) -> int:
        items = self.lists.get(name, [])
        val_str = value.decode("utf-8") if isinstance(value, bytes) else str(value)
        removed = 0
        kept: list[str] = []
        for item in items:
            if item == val_str and (count == 0 or removed < abs(count)):
                removed += 1
            else:
                kept.append(item)
        self.lists[name] = kept
        return removed

    async def blmove(
        self,
        source: str,
        destination: str,
        timeout: int = 1,
        src_dir: str = "RIGHT",
        dst_dir: str = "LEFT",
    ) -> str | None:
        src = self.lists.get(source, [])
        if not src:
            await asyncio.sleep(0.02)
            return None
        item = src.pop(0) if src_dir == "LEFT" else src.pop()
        dst = self.lists.setdefault(destination, [])
        if dst_dir == "LEFT":
            dst.insert(0, item)
        else:
            dst.append(item)
        return item

    async def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return 1


@pytest.mark.asyncio
async def test_process_sync_job_cancelled_error_persists_retryable_state_and_releases_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, _, repo = _seed_entities(db, sync_status=SyncStatus.SYNCING)
            job = SyncJob(repository_id=repo.id, user_id=user.id, status=SyncJobStatus.QUEUED)
            db.add(job)
            db.commit()
            user_id, repo_id, job_id = user.id, repo.id, job.id

        monkeypatch.setattr(sync_worker, "SessionLocal", session_factory)
        fake_redis = FakeAsyncRedis()

        async def _clone_and_wait(*args, **kwargs):
            await asyncio.sleep(5)

        fake_gh = MagicMock()
        fake_gh.get_branch_head_sha = AsyncMock(return_value="sha123")
        fake_gh.clone_repository = AsyncMock(side_effect=_clone_and_wait)

        worker_state: dict[str, object] = {}
        task = asyncio.create_task(
            sync_worker.process_sync_job(
                job_id=job_id,
                repository_id=repo_id,
                user_id=user_id,
                github_service=fake_gh,
                worker_id="w-cancel-1",
                attempt_count=1,
                redis_client=fake_redis,
                worker_state=worker_state,
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        with session_factory() as db:
            refreshed_job = db.get(SyncJob, job_id)
            refreshed_repo = db.get(Repository, repo_id)
            assert refreshed_job is not None and refreshed_repo is not None
            assert refreshed_job.status == SyncJobStatus.QUEUED
            assert refreshed_job.stage == SyncJobStage.QUEUED.value
            assert refreshed_repo.sync_status == SyncStatus.NOT_SYNCED

        assert await fake_redis.get(f"sync_lock:repo:{repo_id}") is None
        assert await fake_redis.get(f"sync_job:lease:{job_id}") is None
        assert worker_state.get("state") == "idle"
        assert worker_state.get("current_job_id") is None
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_process_sync_job_cancelled_error_exhausted_retries_marks_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, _, repo = _seed_entities(db, sync_status=SyncStatus.SYNCING)
            job = SyncJob(repository_id=repo.id, user_id=user.id, status=SyncJobStatus.QUEUED)
            db.add(job)
            db.commit()
            user_id, repo_id, job_id = user.id, repo.id, job.id

        monkeypatch.setattr(sync_worker, "SessionLocal", session_factory)
        fake_redis = FakeAsyncRedis()
        fake_gh = MagicMock()
        fake_gh.get_branch_head_sha = AsyncMock(return_value="sha123")
        fake_gh.clone_repository = AsyncMock(side_effect=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError):
            await sync_worker.process_sync_job(
                job_id=job_id,
                repository_id=repo_id,
                user_id=user_id,
                github_service=fake_gh,
                worker_id="w-cancel-max",
                attempt_count=3,
                redis_client=fake_redis,
            )

        with session_factory() as db:
            refreshed_job = db.get(SyncJob, job_id)
            refreshed_repo = db.get(Repository, repo_id)
            assert refreshed_job is not None and refreshed_repo is not None
            assert refreshed_job.status == SyncJobStatus.FAILED
            assert refreshed_repo.sync_status == SyncStatus.FAILED
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_lifespan_starts_and_cancels_embedded_sync_worker_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.lifespan import lifespan

    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def fake_worker_loop(app_or_service=None, worker_id=None, stop_event=None):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    custom_settings = Settings(
        _env_file=None,
        app_env="development",
        disable_embedded_sync_worker=False,
        disable_embedded_webhook_worker=True,
        run_startup_reconciliation=False,
    )
    monkeypatch.setattr("app.core.lifespan.settings", custom_settings)
    monkeypatch.setattr("app.core.lifespan.init_llm_gateway", lambda a: False)
    monkeypatch.setattr("app.core.lifespan.init_rag_pipeline", lambda a: False)
    monkeypatch.setattr("app.core.lifespan.init_intelligence_services", lambda a: False)
    monkeypatch.setattr("app.core.lifespan.init_history_services", lambda a: False)
    monkeypatch.setattr("app.core.lifespan.init_github_service", AsyncMock(return_value=False))
    monkeypatch.setattr("app.services.sync_worker.sync_worker_loop", fake_worker_loop)

    mock_app = MagicMock()
    mock_app.state = SimpleNamespace()

    async with lifespan(mock_app):
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert mock_app.state.sync_worker_task is not None

    assert mock_app.state.sync_worker_stop_event.is_set()
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_lease_expiry_reclaims_processing_job_within_two_lease_ttls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, _, repo = _seed_entities(db, sync_status=SyncStatus.SYNCING)
            job = SyncJob(
                repository_id=repo.id,
                user_id=user.id,
                status=SyncJobStatus.RUNNING,
                stage=SyncJobStage.CLONING.value,
            )
            db.add(job)
            db.commit()
            user_id, repo_id, job_id = user.id, repo.id, job.id

        monkeypatch.setattr(sync_worker, "SessionLocal", session_factory)
        short_settings = Settings(
            _env_file=None,
            app_env="testing",
            sync_worker_heartbeat_interval_seconds=1,
            sync_worker_lease_ttl_seconds=3,
            sync_job_timeout_seconds=600,
        )
        monkeypatch.setattr(sync_worker, "get_settings", lambda: short_settings)

        fake_redis = FakeAsyncRedis()
        stale_payload = json.dumps(
            {
                "job_id": str(job_id),
                "repository_id": str(repo_id),
                "user_id": str(user_id),
                "attempt_count": 1,
                "claimed_at": time.time() - 3.5,
            }
        )
        await fake_redis.rpush("sync_jobs:processing", stale_payload)

        monkeypatch.setattr(sync_worker, "get_redis_async", AsyncMock(return_value=fake_redis))
        monkeypatch.setattr(sync_worker, "process_sync_job", AsyncMock(return_value=True))

        stop_event = asyncio.Event()
        worker_task = asyncio.create_task(
            sync_worker.sync_worker_loop(
                app_or_service=MagicMock(),
                worker_id="reclaim-tester",
                stop_event=stop_event,
            )
        )
        # Sweep runs every lease_ttl/2 = 1.5s; allow <= 2x lease_ttl (6s)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if sync_worker.process_sync_job.await_count >= 1:
                break
            await asyncio.sleep(0.1)

        stop_event.set()
        await asyncio.wait_for(worker_task, timeout=2.0)

        assert sync_worker.process_sync_job.await_count == 1
        call_kwargs = sync_worker.process_sync_job.await_args.kwargs
        assert call_kwargs["job_id"] == job_id
        assert call_kwargs["attempt_count"] == 2
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_atomic_claim_rejects_terminal_superseded_and_duplicate_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, _, repo = _seed_entities(db, sync_status=SyncStatus.SYNCED, last_sha="good-sha")
            completed_job = SyncJob(
                repository_id=repo.id,
                user_id=user.id,
                status=SyncJobStatus.COMPLETED,
                stage=SyncJobStage.COMPLETED.value,
            )
            superseded_job = SyncJob(
                repository_id=repo.id,
                user_id=user.id,
                status=SyncJobStatus.FAILED,
                stage=SyncJobStage.FAILED.value,
                error_message="Superseded by a forced re-sync.",
            )
            running_job = SyncJob(
                repository_id=repo.id,
                user_id=user.id,
                status=SyncJobStatus.RUNNING,
                stage=SyncJobStage.INDEXING.value,
            )
            db.add_all([completed_job, superseded_job, running_job])
            db.commit()
            user_id, repo_id = user.id, repo.id
            ids = [completed_job.id, superseded_job.id, running_job.id]

        monkeypatch.setattr(sync_worker, "SessionLocal", session_factory)
        fake_redis = FakeAsyncRedis()
        fake_gh = MagicMock()
        fake_gh.clone_repository = AsyncMock()

        for jid in ids:
            res = await sync_worker.process_sync_job(
                job_id=jid,
                repository_id=repo_id,
                user_id=user_id,
                github_service=fake_gh,
                redis_client=fake_redis,
            )
            assert res is True

        fake_gh.clone_repository.assert_not_awaited()
        with session_factory() as db:
            refreshed_repo = db.get(Repository, repo_id)
            assert refreshed_repo is not None
            assert refreshed_repo.sync_status == SyncStatus.SYNCED
            assert refreshed_repo.last_indexed_commit_sha == "good-sha"
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_retryable_failure_resets_job_to_queued_so_attempt_2_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, _, repo = _seed_entities(db, sync_status=SyncStatus.SYNCING)
            job = SyncJob(repository_id=repo.id, user_id=user.id, status=SyncJobStatus.QUEUED)
            db.add(job)
            db.commit()
            user_id, repo_id, job_id = user.id, repo.id, job.id

        monkeypatch.setattr(sync_worker, "SessionLocal", session_factory)
        retry_settings = Settings(
            _env_file=None,
            app_env="testing",
            sync_worker_max_retries=3,
            sync_worker_retry_base_delay_seconds=0.01,
            sync_worker_heartbeat_interval_seconds=1,
            sync_worker_lease_ttl_seconds=10,
            gemini_api_key="test-key-1",
        )
        monkeypatch.setattr(sync_worker, "get_settings", lambda: retry_settings)

        fake_redis = FakeAsyncRedis()
        monkeypatch.setattr(sync_worker, "get_redis_async", AsyncMock(return_value=fake_redis))

        # First run raises transient error; second run succeeds on empty repo
        clone_attempts = 0

        async def _flaky_clone(**kwargs):
            nonlocal clone_attempts
            clone_attempts += 1
            target = Path(kwargs["workspace_path"])
            target.mkdir(parents=True, exist_ok=True)
            if clone_attempts == 1:
                raise RuntimeError("Transient GitHub 502")

        fake_gh = SimpleNamespace(
            get_branch_head_sha=AsyncMock(return_value="sha-retry-ok"),
            clone_repository=AsyncMock(side_effect=_flaky_clone),
        )

        mock_indexer = MagicMock()
        mock_indexer.sync = AsyncMock(return_value={"indexed": 0, "skipped": 0})
        mock_indexer.last_timings_ms = {}
        mock_indexer.last_embedding_metrics = {}
        monkeypatch.setattr(sync_worker, "IncrementalIndexer", lambda **kw: mock_indexer)

        # Enqueue initial payload
        await fake_redis.rpush(
            "sync_jobs",
            json.dumps(
                {
                    "job_id": str(job_id),
                    "repository_id": str(repo_id),
                    "user_id": str(user_id),
                    "attempt_count": 1,
                }
            ),
        )

        stop_event = asyncio.Event()
        worker_task = asyncio.create_task(
            sync_worker.sync_worker_loop(
                app_or_service=fake_gh,
                worker_id="retry-worker",
                stop_event=stop_event,
            )
        )
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            with session_factory() as db:
                cur_job = db.get(SyncJob, job_id)
                if cur_job and cur_job.status == SyncJobStatus.COMPLETED:
                    break
            await asyncio.sleep(0.05)

        stop_event.set()
        await asyncio.wait_for(worker_task, timeout=2.0)

        with session_factory() as db:
            final_job = db.get(SyncJob, job_id)
            final_repo = db.get(Repository, repo_id)
            assert final_job is not None and final_repo is not None
            assert final_job.status == SyncJobStatus.COMPLETED
            assert final_repo.sync_status == SyncStatus.SYNCED
            assert clone_attempts == 2
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_startup_reenqueue_deduplicates_existing_redis_and_preserves_commit_sha(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, _, repo = _seed_entities(db)
            job_in_queue = SyncJob(
                repository_id=repo.id,
                user_id=user.id,
                status=SyncJobStatus.QUEUED,
                commit_sha="sha-already-in-redis",
            )
            job_in_processing = SyncJob(
                repository_id=repo.id,
                user_id=user.id,
                status=SyncJobStatus.QUEUED,
                commit_sha="sha-in-processing",
            )
            job_missing_from_redis = SyncJob(
                repository_id=repo.id,
                user_id=user.id,
                status=SyncJobStatus.QUEUED,
                commit_sha="sha-recover-me",
            )
            db.add_all([job_in_queue, job_in_processing, job_missing_from_redis])
            db.commit()
            q_id, p_id, m_id = job_in_queue.id, job_in_processing.id, job_missing_from_redis.id
            repo_id, user_id = repo.id, user.id

        monkeypatch.setattr(sync_worker, "SessionLocal", session_factory)
        fake_redis = FakeAsyncRedis()
        await fake_redis.rpush(
            "sync_jobs",
            json.dumps({"job_id": str(q_id), "repository_id": str(repo_id), "user_id": str(user_id)}),
        )
        await fake_redis.rpush(
            "sync_jobs:processing",
            json.dumps({"job_id": str(p_id), "repository_id": str(repo_id), "user_id": str(user_id)}),
        )

        # Prevent loop body from consuming queued items so we can inspect Redis lists directly
        stop_event = asyncio.Event()

        async def _stop_after_startup(*args, **kwargs):
            stop_event.set()
            return True

        monkeypatch.setattr(sync_worker, "get_redis_async", AsyncMock(return_value=fake_redis))
        monkeypatch.setattr(sync_worker, "process_sync_job", _stop_after_startup)

        # Trigger stop immediately after startup recovery via blmove hook
        orig_blmove = fake_redis.blmove

        async def _blmove_and_stop(*args, **kwargs):
            stop_event.set()
            return None

        fake_redis.blmove = _blmove_and_stop  # type: ignore[method-assign]
        await sync_worker.sync_worker_loop(
            app_or_service=MagicMock(),
            worker_id="dedupe-worker",
            stop_event=stop_event,
        )
        fake_redis.blmove = orig_blmove  # type: ignore[method-assign]

        queued_items = [json.loads(x) for x in fake_redis.lists.get("sync_jobs", [])]
        queued_ids = [x["job_id"] for x in queued_items]
        assert queued_ids.count(str(q_id)) == 1
        assert str(p_id) not in queued_ids
        assert queued_ids.count(str(m_id)) == 1
        recovered_item = next(x for x in queued_items if x["job_id"] == str(m_id))
        assert recovered_item["target_commit_sha"] == "sha-recover-me"
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_idempotency_skip_queries_live_chunk_count_and_m1_config_is_wired(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, _, repo = _seed_entities(db, sync_status=SyncStatus.SYNCED, last_sha="deadbeef")
            # Denormalized chunk_count is stale (>0), while actual code_chunks in DB is 0!
            repo.file_count = 1
            repo.chunk_count = 10
            db.add(
                RepositoryFile(
                    repository_id=repo.id,
                    path="app.py",
                    language="python",
                    content_hash="abc",
                    size_bytes=20,
                    line_count=1,
                )
            )
            job = SyncJob(repository_id=repo.id, user_id=user.id, status=SyncJobStatus.QUEUED)
            db.add(job)
            db.commit()
            user_id, repo_id, job_id = user.id, repo.id, job.id

        monkeypatch.setattr(sync_worker, "SessionLocal", session_factory)
        cfg = Settings(
            _env_file=None,
            app_env="testing",
            gemini_api_key="test-key-m1",
            embedding_max_retries=5,
            embedding_max_retry_delay_seconds=22.0,
            embedding_circuit_failure_threshold=7,
            embedding_circuit_cooldown_seconds=55.0,
        )
        monkeypatch.setattr(sync_worker, "get_settings", lambda: cfg)

        captured_provider_kwargs: dict[str, object] = {}

        class _FakeProvider:
            def __init__(self, **kwargs):
                captured_provider_kwargs.update(kwargs)

            async def aclose(self):
                pass

        monkeypatch.setattr(sync_worker, "GeminiEmbeddingProvider", _FakeProvider)
        mock_emb_svc = MagicMock()
        mock_emb_svc.aclose = AsyncMock()
        monkeypatch.setattr(sync_worker, "CachedEmbeddingService", lambda **kw: mock_emb_svc)

        async def _clone_repo(**kwargs):
            target = Path(kwargs["workspace_path"])
            target.mkdir(parents=True, exist_ok=True)
            (target / "app.py").write_text("def ok():\n    return 1\n", encoding="utf-8")

        fake_gh = MagicMock()
        fake_gh.clone_repository = AsyncMock(side_effect=_clone_repo)

        mock_indexer = MagicMock()
        mock_indexer.sync = AsyncMock(
            return_value={"indexed": 1, "skipped": 0, "files_chunked": 1, "chunks_generated": 1, "chunks_persisted": 0}
        )
        mock_indexer.last_timings_ms = {}
        mock_indexer.last_embedding_metrics = {}
        monkeypatch.setattr(sync_worker, "IncrementalIndexer", lambda **kw: mock_indexer)

        fake_redis = FakeAsyncRedis()
        res = await sync_worker.process_sync_job(
            job_id=job_id,
            repository_id=repo_id,
            user_id=user_id,
            github_service=fake_gh,
            target_commit_sha="deadbeef",
            force=False,
            redis_client=fake_redis,
        )

        # Live chunk count was 0, so idempotency skip did NOT fire; Step 9 failed closed on 0 persisted chunks
        assert res is False
        assert mock_indexer.sync.await_count == 1
        assert captured_provider_kwargs["max_retries"] == 5
        assert captured_provider_kwargs["max_retry_delay"] == 22.0
        assert captured_provider_kwargs["circuit_failure_threshold"] == 7
        assert captured_provider_kwargs["circuit_cooldown_seconds"] == 55.0
        assert captured_provider_kwargs["rate_limiter"] is not None
    finally:
        engine.dispose()


def test_request_sync_commits_atomically_before_enqueue_and_handles_503_rollback() -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, _, repo = _seed_entities(db, sync_status=SyncStatus.NOT_SYNCED)

            class _ImmediateCompletingQueue:
                def enqueue(self, job: SyncJob, repository: Repository, target_commit_sha: str | None = None) -> None:
                    # Assert DB already committed QUEUED job + SYNCING repo BEFORE enqueue runs
                    with session_factory() as check_db:
                        seen_job = check_db.get(SyncJob, job.id)
                        seen_repo = check_db.get(Repository, repository.id)
                        assert seen_job is not None and seen_job.status == SyncJobStatus.QUEUED
                        assert seen_job.commit_sha == "target-sha-1"
                        assert seen_repo is not None and seen_repo.sync_status == SyncStatus.SYNCING
                        # Simulate synchronous worker finishing immediately
                        seen_job.status = SyncJobStatus.COMPLETED
                        seen_repo.sync_status = SyncStatus.SYNCED
                        check_db.commit()

            service = RepositorySyncService(RepositoryRepository(db), _ImmediateCompletingQueue())
            job = service.request_sync(repo.id, user.id, target_commit_sha="target-sha-1")
            assert job.commit_sha == "target-sha-1"

            with session_factory() as verify_db:
                final_repo = verify_db.get(Repository, repo.id)
                assert final_repo is not None
                # Must NOT overwrite SYNCED back to SYNCING!
                assert final_repo.sync_status == SyncStatus.SYNCED

            # Now verify 503 compensation when Redis enqueue fails
            class _FailingQueue:
                def enqueue(self, job: SyncJob, repository: Repository) -> None:
                    raise ConnectionError("Redis unavailable")

            service_fail = RepositorySyncService(RepositoryRepository(db), _FailingQueue())
            with pytest.raises(APIError) as exc_info:
                service_fail.request_sync(repo.id, user.id, target_commit_sha="sha-fail")
            assert exc_info.value.status_code == 503

            with session_factory() as verify_db:
                failed_repo = verify_db.get(Repository, repo.id)
                assert failed_repo is not None
                assert failed_repo.sync_status == SyncStatus.FAILED

            # Verify legacy 2-arg SyncJobQueue double works even when target_commit_sha is passed
            seen_two_arg: list[str] = []

            class _TwoArgQueue:
                def enqueue(self, job: SyncJob, repository: Repository) -> None:
                    seen_two_arg.append(str(job.id))

            service_2arg = RepositorySyncService(RepositoryRepository(db), _TwoArgQueue())
            job2 = service_2arg.request_sync(repo.id, user.id, force=True, target_commit_sha="sha-2arg")
            assert seen_two_arg == [str(job2.id)]
    finally:
        engine.dispose()
