"""Regression & unit tests for the 6 indexing pipeline performance & reliability fixes.

Covers:
1. (P0) Systemic embedding errors fail fast without sequential per-file retries, while
   isolatable errors still isolate per file so valid files persist.
2. (P0) Per-stage timing, failure counts, error classification, and stage-specific
   timeout reporting in `process_sync_job`.
3. (P1) Targeted DB-side aggregated metadata loading (`GROUP BY file_id` scoped to scanned files).
4. (P1) Bounded producer/consumer file-batch pipelining with ordered DB persistence.
5. (P1) Configurable semaphore-bounded sync-job concurrency in `sync_worker_loop`.
6. (P2) Granular progress substages (`files_prepared`, `chunks_generated`,
   `embedding_batch_started`, `embedding_batch_completed`, `db_persistence_started`,
   `db_persistence_completed`) and `_publish_sync_progress` messages.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from ai.embeddings.client import (
    AuthenticationError,
    InvalidRequestError,
    ProviderUnavailableError,
    RateLimitError,
)
from app.core.config import Settings
from app.core.database import Base
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.models.sync_job import SyncJob, SyncJobStage, SyncJobStatus
from app.models.user import User
from app.services import sync_worker
from app.services.sync_worker import (
    _publish_sync_progress,
    process_sync_job,
    sync_worker_loop,
)
from indexer.incremental import (
    IncrementalIndexer,
    IndexingError,
    classify_embedding_error,
)
from scanner.walker import FileWalker


def _make_sqlite_session_factory() -> tuple[Any, sessionmaker]:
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
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _deterministic_vec(seed: float = 1.0, dim: int = 768) -> list[float]:
    val = (1.0 / (dim**0.5)) * (1.0 if seed >= 0 else -1.0)
    return [val] * dim


def _seed_user_and_repo(db: Any, *, sync_status: SyncStatus = SyncStatus.SYNCING) -> tuple[User, Repository]:
    user = User(
        id=uuid4(),
        github_id=f"gh-{uuid4().hex[:8]}",
        login=f"user-{uuid4().hex[:6]}",
        email=f"u-{uuid4().hex[:6]}@example.com",
    )
    inst = GitHubInstallation(
        id=uuid4(),
        user_id=user.id,
        installation_id=str(uuid4().int % 10_000_000_000),
        account_login="test-org",
        permissions={"contents": "read"},
    )
    repo = Repository(
        id=uuid4(),
        user_id=user.id,
        installation_id=inst.id,
        github_repo_id=str(uuid4().int % 1_000_000_000),
        owner="test-org",
        name=f"repo-{uuid4().hex[:6]}",
        default_branch="main",
        sync_status=sync_status,
    )
    db.add_all([user, inst, repo])
    db.commit()
    return user, repo


# ---------------------------------------------------------------------------
# Fix 1 (P0): Systemic vs. Isolatable Embedding Error Handling
# ---------------------------------------------------------------------------


def test_classify_embedding_error_distinguishes_systemic_and_isolatable() -> None:
    assert classify_embedding_error(RateLimitError("429")) == ("rate_limit", True)
    assert classify_embedding_error(AuthenticationError("401")) == ("authentication", True)
    assert classify_embedding_error(ProviderUnavailableError("503")) == ("provider_unavailable", True)
    assert classify_embedding_error(TimeoutError("timed out")) == ("timeout", True)
    assert classify_embedding_error(InvalidRequestError("bad input")) == ("invalid_request", False)
    assert classify_embedding_error(RuntimeError("unexpected bad token")) == ("embedding_error", False)


@pytest.mark.asyncio
async def test_systemic_bulk_embedding_error_fails_fast_without_per_file_retries(
    tmp_path: Path,
) -> None:
    """P0: A 429/5xx/auth/timeout error on bulk embedding must NOT trigger N per-file retries."""
    engine, session_factory = _make_sqlite_session_factory()
    try:
        repo_dir = tmp_path / "repo_systemic_fail"
        repo_dir.mkdir(parents=True, exist_ok=True)
        for i in range(5):
            (repo_dir / f"mod_{i}.py").write_text(
                f"def fn_{i}():\n    return {i}\n", encoding="utf-8"
            )
        scanned = FileWalker().walk(str(repo_dir))

        with session_factory() as db:
            _, repo = _seed_user_and_repo(db)
            repo_id = repo.id

        call_count = 0

        class _RateLimitedEmbeddingService:
            dimensions = 768
            model_name = "jina-embeddings-v2-base-code"
            profile_version = "jina-code-v1"

            async def embed_documents(self, texts: list[str]) -> list[list[float]]:
                nonlocal call_count
                call_count += 1
                raise RateLimitError("Jina 429 quota exceeded")

            async def embed_batch(self, texts: list[str]) -> list[list[float]]:
                return await self.embed_documents(texts)

        indexer = IncrementalIndexer(
            db_session=session_factory,
            embedding_service=_RateLimitedEmbeddingService(),
            file_batch_size=64,
        )

        with pytest.raises(IndexingError) as exc_info:
            await indexer.sync(repository_id=repo_id, scanned_files=scanned, root_path=str(repo_dir))

        # Must make exactly ONE bulk call — zero sequential per-file retries!
        assert call_count == 1
        assert exc_info.value.stage == "embed"
        assert exc_info.value.error_classification == "rate_limit"
        assert exc_info.value.stage_failures.get("embed_systemic") == 1
        assert exc_info.value.stats["files_failed"] == 5
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_isolatable_bulk_embedding_error_falls_back_per_file_and_persists_valid_files(
    tmp_path: Path,
) -> None:
    """P0: Non-systemic InvalidRequestError isolates per file so valid files still persist."""
    engine, session_factory = _make_sqlite_session_factory()
    try:
        repo_dir = tmp_path / "repo_isolatable_fail"
        repo_dir.mkdir(parents=True, exist_ok=True)
        (repo_dir / "good.py").write_text("def good_fn():\n    return 1\n", encoding="utf-8")
        (repo_dir / "bad.py").write_text("def poison_token():\n    return 2\n", encoding="utf-8")
        scanned = FileWalker().walk(str(repo_dir))

        with session_factory() as db:
            _, repo = _seed_user_and_repo(db)
            repo_id = repo.id

        call_count = 0

        class _SingleBadFileEmbeddingService:
            dimensions = 768
            model_name = "jina-embeddings-v2-base-code"
            profile_version = "jina-code-v1"

            async def embed_documents(self, texts: list[str]) -> list[list[float]]:
                nonlocal call_count
                call_count += 1
                if any("poison_token" in t for t in texts):
                    raise InvalidRequestError("Malformed payload for poison_token")
                return [_deterministic_vec(float(i + 1)) for i in range(len(texts))]

            async def embed_batch(self, texts: list[str]) -> list[list[float]]:
                return await self.embed_documents(texts)

        indexer = IncrementalIndexer(
            db_session=session_factory,
            embedding_service=_SingleBadFileEmbeddingService(),
            file_batch_size=64,
        )

        with pytest.raises(IndexingError) as exc_info:
            await indexer.sync(repository_id=repo_id, scanned_files=scanned, root_path=str(repo_dir))

        # 1 bulk call + 2 per-file isolation calls
        assert call_count == 3
        assert exc_info.value.stats["indexed"] == 1
        assert exc_info.value.stats["files_failed"] == 1
        assert exc_info.value.error_classification == "invalid_request"
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Fix 2 (P0): Stage-Specific Timeout & Error Reporting
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_worker_timeout_reports_actual_failing_stage(db_session, monkeypatch) -> None:
    """P0: Timeout during db_persist must report stage 'db_persist', not generic Jina quota."""
    repo_id = uuid4()
    job_id = uuid4()
    user_id = uuid4()
    inst_id = uuid4()

    installation = GitHubInstallation(
        id=inst_id, user_id=user_id, installation_id="123456", account_login="test-owner"
    )
    repo = Repository(
        id=repo_id,
        user_id=user_id,
        installation_id=inst_id,
        github_repo_id="gh-timeout-stage",
        owner="test-owner",
        name="test-repo",
        default_branch="main",
        sync_status=SyncStatus.NOT_SYNCED,
    )
    job = SyncJob(id=job_id, repository_id=repo_id, user_id=user_id, status=SyncJobStatus.QUEUED)
    db_session.add_all([installation, repo, job])
    db_session.commit()

    monkeypatch.setattr("app.services.sync_worker.SessionLocal", lambda: db_session)
    monkeypatch.setattr(db_session, "close", lambda: None)

    mock_github = MagicMock()
    mock_github.clone_repository = AsyncMock()
    mock_github.get_branch_head_sha = AsyncMock(return_value="a" * 40)

    mock_walker = MagicMock()
    mock_walker.walk.return_value = []
    monkeypatch.setattr("app.services.sync_worker.FileWalker", lambda: mock_walker)

    mock_redis = AsyncMock()
    monkeypatch.setattr("app.services.sync_worker.get_redis_async", AsyncMock(return_value=mock_redis))

    mock_embedding_service = MagicMock()
    mock_embedding_service.aclose = AsyncMock()
    monkeypatch.setattr("app.services.sync_worker.EmbeddingService", lambda **kw: mock_embedding_service)
    monkeypatch.setattr("app.services.sync_worker.JinaEmbeddingProvider", MagicMock())

    class _SlowDbIndexer:
        def __init__(self, **kwargs: Any) -> None:
            self.current_stage = "db_persist"

        def get_stage_diagnostics(self) -> dict[str, Any]:
            return {
                "current_stage": "db_persist",
                "stage_timings_ms": {"embed_ms": 120.5, "db_persist_ms": 5000.0},
                "stage_failures": {},
                "error_classification": None,
            }

        async def sync(self, **kwargs: Any) -> dict[str, int]:
            raise TimeoutError("simulated timeout")

    monkeypatch.setattr("app.services.sync_worker.IncrementalIndexer", _SlowDbIndexer)

    ok = await process_sync_job(
        job_id=job_id,
        repository_id=repo_id,
        user_id=user_id,
        github_service=mock_github,
    )
    assert ok is False

    updated_job = db_session.get(SyncJob, job_id)
    assert updated_job is not None
    assert updated_job.status == SyncJobStatus.FAILED
    assert "db_persist" in (updated_job.error_message or "")
    assert "JINA_API_KEY" not in (updated_job.error_message or "")
    assert isinstance(updated_job.stats, dict)
    assert updated_job.stats.get("failed_stage") == "db_persist"
    assert updated_job.stats.get("error_classification") == "timeout"
    assert updated_job.stats.get("stage_failures", {}).get("db_persist") == 1


# ---------------------------------------------------------------------------
# Fix 3 (P1): Targeted DB-Side Aggregated Metadata Loading
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_metadata_loading_uses_targeted_grouped_query_not_full_repo_scan(
    tmp_path: Path,
) -> None:
    """P1: Startup chunk inspection must use GROUP BY file_id with IN clause, never full SELECT metadata."""
    engine, session_factory = _make_sqlite_session_factory()
    try:
        repo_dir = tmp_path / "repo_targeted_meta"
        repo_dir.mkdir(parents=True, exist_ok=True)
        src = "def alpha():\n    return 1\n"
        (repo_dir / "alpha.py").write_text(src, encoding="utf-8")
        scanned = FileWalker().walk(str(repo_dir))

        with session_factory() as db:
            _, repo = _seed_user_and_repo(db)
            repo_id = repo.id
            db.add(
                RepositoryFile(
                    id=uuid4(),
                    repository_id=repo_id,
                    path="alpha.py",
                    language="python",
                    size_bytes=len(src),
                    line_count=2,
                    content_hash=hashlib.sha256(src.encode("utf-8")).hexdigest(),
                )
            )
            db.commit()

        executed_sql: list[str] = []

        def capture_sql(conn, cursor, statement, parameters, context, executemany):
            executed_sql.append(statement)

        class _HealthyEmbedder:
            dimensions = 768
            model_name = "jina-embeddings-v2-base-code"
            profile_version = "jina-code-v1"

            async def embed_documents(self, texts: list[str]) -> list[list[float]]:
                return [_deterministic_vec(float(i + 1)) for i in range(len(texts))]

        indexer = IncrementalIndexer(
            db_session=session_factory,
            embedding_service=_HealthyEmbedder(),
        )
        event.listen(engine, "before_cursor_execute", capture_sql)
        try:
            stats = await indexer.sync(
                repository_id=repo_id, scanned_files=scanned, root_path=str(repo_dir)
            )
        finally:
            event.remove(engine, "before_cursor_execute", capture_sql)

        assert stats["indexed"] == 1
        assert not any("SELECT file_id, metadata FROM code_chunks" in s for s in executed_sql)
        assert any(
            "FROM code_chunks" in s and "GROUP BY file_id" in s and "file_id IN" in s
            for s in executed_sql
        )
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Fix 4 (P1) & Fix 6 (P2): Bounded Batch Pipelining & Granular Progress Events
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bounded_batch_pipelining_and_granular_progress_events(tmp_path: Path) -> None:
    """P1 & P2: Multiple file batches run through bounded pipeline and emit all 6 substage progress events."""
    engine, session_factory = _make_sqlite_session_factory()
    try:
        repo_dir = tmp_path / "repo_pipeline"
        repo_dir.mkdir(parents=True, exist_ok=True)
        for i in range(5):
            (repo_dir / f"file_{i}.py").write_text(
                f"def func_{i}(x):\n    return x + {i}\n", encoding="utf-8"
            )
        scanned = FileWalker().walk(str(repo_dir))

        with session_factory() as db:
            _, repo = _seed_user_and_repo(db)
            repo_id = repo.id

        class _SlowEmbedder:
            dimensions = 768
            model_name = "jina-embeddings-v2-base-code"
            profile_version = "jina-code-v1"

            async def embed_documents(self, texts: list[str]) -> list[list[float]]:
                await asyncio.sleep(0.01)
                return [_deterministic_vec(float(i + 1)) for i in range(len(texts))]

        events: list[dict[str, Any]] = []

        async def _capture_progress(payload: dict[str, Any]) -> None:
            events.append(payload)

        indexer = IncrementalIndexer(
            db_session=session_factory,
            embedding_service=_SlowEmbedder(),
            file_batch_size=2,
            pipeline_prefetch_batches=2,
        )
        stats = await indexer.sync(
            repository_id=repo_id,
            scanned_files=scanned,
            root_path=str(repo_dir),
            progress_callback=_capture_progress,
        )

        assert stats["indexed"] == 5
        assert stats["chunks_persisted"] >= 5

        substages = {e.get("substage") for e in events}
        expected_substages = {
            "files_prepared",
            "chunks_generated",
            "embedding_batch_started",
            "embedding_batch_completed",
            "db_persistence_started",
            "db_persistence_completed",
        }
        assert expected_substages.issubset(substages)

        # Verify batch persistence order was strictly monotonic (1, 2, 3)
        persisted_batches = [
            e["batch_index"] for e in events if e.get("substage") == "db_persistence_completed"
        ]
        assert persisted_batches == [1, 2, 3]
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_publish_sync_progress_formats_substage_messages() -> None:
    """P2: _publish_sync_progress emits clear human-readable messages for each substage."""
    mock_redis = AsyncMock()
    user_id = uuid4()
    repo_id = uuid4()
    job_id = uuid4()

    for substage, expected_fragment in [
        ("files_prepared", "Prepared files"),
        ("chunks_generated", "Generated 12 code chunks"),
        ("embedding_batch_started", "Embedding 12 chunks"),
        ("embedding_batch_completed", "Embedded 12 code chunks"),
        ("db_persistence_started", "Persisting indexed chunks"),
        ("db_persistence_completed", "Persisted 64 / 128 files"),
    ]:
        await _publish_sync_progress(
            mock_redis,
            user_id=user_id,
            repository_id=repo_id,
            job_id=job_id,
            stage=SyncJobStage.INDEXING.value,
            stats={
                "substage": substage,
                "batch_index": 1,
                "total_batches": 2,
                "chunks_generated": 12,
                "embedding_batch_chunks": 12,
                "chunks_embedded": 12,
                "current_file_index": 64,
                "files_scanned": 128,
            },
        )
        published_raw = mock_redis.publish.call_args[0][1]
        published = json.loads(published_raw)["data"]
        assert expected_fragment in published["message"]


# ---------------------------------------------------------------------------
# Fix 5 (P1): Configurable Bounded Sync-Job Concurrency
# ---------------------------------------------------------------------------


def test_config_validates_sync_concurrency_and_pipeline_prefetch() -> None:
    cfg = Settings(_env_file=None)
    assert cfg.sync_worker_max_concurrent_jobs == 2
    assert cfg.indexer_pipeline_prefetch_batches == 2
    assert cfg.embedding_max_concurrency == 5

    with pytest.raises(ValueError, match="SYNC_WORKER_MAX_CONCURRENT_JOBS"):
        Settings(_env_file=None, sync_worker_max_concurrent_jobs=0)
    with pytest.raises(ValueError, match="INDEXER_PIPELINE_PREFETCH_BATCHES"):
        Settings(_env_file=None, indexer_pipeline_prefetch_batches=0)


@pytest.mark.asyncio
async def test_sync_worker_loop_runs_multiple_jobs_concurrently_within_semaphore_bound(
    monkeypatch,
) -> None:
    """P1: sync_worker_loop executes up to sync_worker_max_concurrent_jobs concurrently without exceeding cap."""
    jobs = [
        json.dumps(
            {
                "job_id": str(uuid4()),
                "repository_id": str(uuid4()),
                "user_id": str(uuid4()),
                "attempt_count": 1,
            }
        ).encode("utf-8")
        for _ in range(4)
    ]
    queue_iter = iter(jobs)

    async def fake_blmove(*args: Any, **kwargs: Any) -> Any:
        try:
            return next(queue_iter)
        except StopIteration:
            await asyncio.sleep(0.02)
            return None

    mock_redis = MagicMock()
    mock_redis.blmove = AsyncMock(side_effect=fake_blmove)
    mock_redis.lrange = AsyncMock(return_value=[])
    mock_redis.lrem = AsyncMock(return_value=1)
    mock_redis.rpush = AsyncMock(return_value=1)
    mock_redis.lpush = AsyncMock(return_value=1)

    in_flight = 0
    max_observed_concurrency = 0
    completed = 0
    all_done = asyncio.Event()

    async def fake_process_sync_job(**kwargs: Any) -> bool:
        nonlocal in_flight, max_observed_concurrency, completed
        in_flight += 1
        max_observed_concurrency = max(max_observed_concurrency, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        completed += 1
        if completed >= len(jobs):
            all_done.set()
        return True

    custom_settings = Settings(_env_file=None, sync_worker_max_concurrent_jobs=2)
    monkeypatch.setattr(sync_worker, "get_settings", lambda: custom_settings)
    monkeypatch.setattr(sync_worker, "get_redis_async", AsyncMock(return_value=mock_redis))
    monkeypatch.setattr(sync_worker, "process_sync_job", fake_process_sync_job)

    stop_event = asyncio.Event()
    loop_task = asyncio.create_task(
        sync_worker_loop(worker_id="test-concurrent-worker", stop_event=stop_event)
    )
    await asyncio.wait_for(all_done.wait(), timeout=5.0)
    stop_event.set()
    await asyncio.wait_for(loop_task, timeout=5.0)

    assert completed == 4
    assert max_observed_concurrency == 2
