"""Phase 1 tests: indexing reliability, failure propagation, sync status consistency, and retry recovery."""

from __future__ import annotations

import hashlib
import math
from types import SimpleNamespace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from ai.embeddings.client import EmbeddingProfile
from app.core.database import Base
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.models.sync_job import SyncJob, SyncJobStage, SyncJobStatus
from app.models.user import User
import app.services.sync_worker as sync_worker
from indexer.incremental import IncrementalIndexer, IndexingError, should_reindex
from scanner.walker import FileWalker


def _make_sqlite_session_factory() -> tuple[Any, sessionmaker]:
    """Create an isolated in-memory SQLite engine and sessionmaker matching app ORM models."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for table in Base.metadata.tables.values():
        postgres_indexes = [
            idx
            for idx in list(table.indexes)
            if any(
                "to_tsvector" in str(getattr(expr, "text", expr))
                or idx.dialect_options.get("postgresql", {}).get("using") in ("hnsw", "gin")
                for expr in idx.expressions
            )
        ]
        for idx in postgres_indexes:
            table.indexes.remove(idx)
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _deterministic_vec(seed: float = 1.0, dim: int = 768) -> list[float]:
    raw = [seed + (i % 7) * 0.1 for i in range(dim)]
    norm = math.sqrt(sum(v * v for v in raw))
    return [v / norm for v in raw]


class _FakeEmbeddingService:
    """Configurable test embedding service simulating success, 429 failures, or partial failures."""

    dimensions = 768
    model = "gemini-embedding-001"
    profile_version = "v2"
    document_task_type = "RETRIEVAL_DOCUMENT"

    def __init__(
        self,
        *,
        fail_all_exc: Exception | None = None,
        fail_substring: str | None = None,
        fail_substring_exc: Exception | None = None,
    ) -> None:
        self.fail_all_exc = fail_all_exc
        self.fail_substring = fail_substring
        self.fail_substring_exc = fail_substring_exc
        self.calls: list[list[str]] = []
        self.closed = False

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.fail_all_exc is not None:
            raise self.fail_all_exc
        if self.fail_substring and any(self.fail_substring in t for t in texts):
            raise self.fail_substring_exc or RuntimeError(
                "HTTP 429 Too Many Requests: rate limit exceeded"
            )
        return [_deterministic_vec(float(i + 1)) for i in range(len(texts))]

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return await self.embed_documents(texts)

    async def aclose(self) -> None:
        self.closed = True


class _FakeProviderForWorker(_FakeEmbeddingService):
    """Provider shape consumed by CachedEmbeddingService inside sync_worker."""

    provider_name = "gemini"
    embedding_dimensions = 768
    model_name = "models/gemini-embedding-001"
    query_task_type = "CODE_RETRIEVAL_QUERY"
    profile = EmbeddingProfile.v2_gemini()


class _FakeGitHubService:
    """Offline stand-in for GitHubAppService that copies workspace fixtures into clone_dir."""

    def __init__(self, source_files: dict[str, str], head_sha: str = "commit-sha-111") -> None:
        self.source_files = source_files
        self.head_sha = head_sha

    async def get_branch_head_sha(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> str:
        return self.head_sha

    async def clone_repository(
        self,
        *args: Any,
        workspace_path: str = "",
        **kwargs: Any,
    ) -> None:
        root = Path(workspace_path)
        root.mkdir(parents=True, exist_ok=True)
        for rel_path, content in self.source_files.items():
            target = root / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")


def _seed_repo_entities(
    session: Session,
    *,
    sync_status: SyncStatus = SyncStatus.SYNCING,
    last_indexed_commit_sha: str | None = None,
    file_count: int = 0,
    chunk_count: int = 0,
) -> tuple[User, GitHubInstallation, Repository, SyncJob]:
    user = User(
        id=uuid4(),
        github_id=f"gh-{uuid4().hex[:8]}",
        login=f"dev-{uuid4().hex[:6]}",
        email="phase1@example.com",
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
        github_repo_id=int(uuid4().int % 1_000_000_000),
        owner="test-org",
        name="phase1-repo",
        default_branch="main",
        sync_status=sync_status,
        last_indexed_commit_sha=last_indexed_commit_sha,
        file_count=file_count,
        chunk_count=chunk_count,
    )
    job = SyncJob(
        id=uuid4(),
        repository_id=repo.id,
        user_id=user.id,
        status=SyncJobStatus.QUEUED,
        stage=SyncJobStage.QUEUED.value,
    )
    session.add_all([user, inst, repo, job])
    session.commit()
    return user, inst, repo, job


def _scan_dir(repo_dir: Path, files: dict[str, str]) -> list[Any]:
    for rel_path, content in files.items():
        fpath = repo_dir / rel_path
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding="utf-8")
    return FileWalker().walk(str(repo_dir))


class _FakeAsyncRedisForPhase1:
    """Minimal in-memory async Redis double supporting locks, pubsub, and rate limiter scripts."""

    def __init__(self) -> None:
        self._kv: dict[str, Any] = {}

    async def set(self, key: str, value: Any, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self._kv:
            return False
        self._kv[key] = value
        return True

    async def get(self, key: str) -> Any:
        return self._kv.get(key)

    async def mget(self, keys: list[str]) -> list[Any]:
        return [self._kv.get(k) for k in keys]

    async def delete(self, *keys: str) -> int:
        deleted = 0
        for k in keys:
            if k in self._kv:
                del self._kv[k]
                deleted += 1
        return deleted

    async def eval(self, script: str, numkeys: int, *args: Any) -> Any:
        if "ZREMRANGEBYSCORE" in script:
            return [1, "0"]
        return 1

    async def publish(self, channel: str, message: str) -> int:
        return 1

    async def scan(self, cursor: int = 0, match: str | None = None, count: int = 100) -> tuple[int, list[str]]:
        return (0, [])

    async def scan_iter(self, match: str | None = None, count: int = 100):
        if False:
            yield ""


def _patch_sync_worker_deps(
    monkeypatch: pytest.MonkeyPatch,
    *,
    session_factory: sessionmaker,
    provider: _FakeProviderForWorker,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(sync_worker, "SessionLocal", session_factory)
    monkeypatch.setattr(sync_worker, "AsyncSessionLocal", session_factory)
    monkeypatch.setattr(sync_worker, "GeminiEmbeddingProvider", lambda **kwargs: provider)
    monkeypatch.setattr(sync_worker, "get_redis_async", AsyncMock(return_value=_FakeAsyncRedisForPhase1()))
    monkeypatch.setenv("GEMINI_API_KEY", "test-fake-gemini-key-for-unit-tests")
    base_settings = sync_worker.get_settings()
    settings = base_settings.model_copy(
        update={
            "sync_worker_clone_root": str(tmp_path / "sync_clones"),
            "sync_worker_indexing_timeout_seconds": 60,
            "sync_worker_lock_ttl_seconds": 60,
            "sync_worker_heartbeat_interval_seconds": 10,
            "sync_worker_lease_ttl_seconds": 60,
            "sync_worker_repo_lock_ttl_seconds": 60,
            "embedding_provider": "gemini",
            "embedding_dimensions": 768,
            "embedding_profile_version": "v2",
            "gemini_api_key": "test-fake-gemini-key-for-unit-tests",
            "gemini_api_keys": "",
            "gemini_embedding_model": "gemini-embedding-001",
        }
    )
    monkeypatch.setattr(sync_worker, "get_settings", lambda: settings)


@pytest.mark.asyncio
async def test_phase1_successful_indexing_updates_stats_and_status(tmp_path: Path) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            _, _, repo, _ = _seed_repo_entities(db)
            repo_id = repo.id

        repo_dir = tmp_path / "repo_ok"
        files = {
            "app.py": "def greet(name: str) -> str:\n    return f'hello {name}'\n",
            "math_utils.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
        }
        scanned = _scan_dir(repo_dir, files)
        embedder = _FakeEmbeddingService()
        indexer = IncrementalIndexer(db_session=session_factory, embedding_service=embedder)

        stats = await indexer.sync(repository_id=repo_id, scanned_files=scanned, root_path=str(repo_dir))

        assert stats["files_scanned"] == 2
        assert stats["files_indexable"] == 2
        assert stats["files_skipped"] == 0
        assert stats["files_chunked"] == 2
        assert stats["files_embedded"] == 2
        assert stats["files_persisted"] == 2
        assert stats["indexed"] == 2
        assert stats["files_failed"] == 0
        assert stats["chunks_generated"] >= 2
        assert stats["chunks_embedded"] == stats["chunks_generated"]
        assert stats["chunks_persisted"] == stats["chunks_generated"]
        assert stats["chunks_failed"] == 0
        assert stats["embedding_failed"] == 0
        assert stats["chunk_persistence_failed"] == 0

        with session_factory() as db:
            row = db.execute(
                text(
                    "SELECT sync_status, active_index_generation, last_sync_error "
                    "FROM repositories WHERE id = :rid"
                ),
                {"rid": repo_id.hex},
            ).fetchone()
            assert row is not None
            assert row[0] == "SYNCED"
            assert row[1] is not None
            assert row[2] is None

            file_count = db.execute(
                text("SELECT COUNT(*) FROM repository_files WHERE repository_id = :rid"),
                {"rid": repo_id.hex},
            ).scalar()
            chunk_count = db.execute(
                text("SELECT COUNT(*) FROM code_chunks WHERE repository_id = :rid"),
                {"rid": repo_id.hex},
            ).scalar()
            assert file_count == 2
            assert chunk_count == stats["chunks_persisted"]

        # Re-running with unchanged files must skip them cleanly while preserving SYNCED status
        rerun_stats = await indexer.sync(repository_id=repo_id, scanned_files=scanned, root_path=str(repo_dir))
        assert rerun_stats["files_scanned"] == 2
        assert rerun_stats["files_indexable"] == 2
        assert rerun_stats["files_skipped"] == 2
        assert rerun_stats["skipped"] == 2
        assert rerun_stats["files_persisted"] == 0
        assert rerun_stats["files_failed"] == 0
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_phase1_embedding_api_429_failure_fails_repo_and_preserves_error(tmp_path: Path) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            _, _, repo, _ = _seed_repo_entities(db)
            repo_id = repo.id

        repo_dir = tmp_path / "repo_429"
        files = {
            "server.py": "def start_server():\n    return 'listening'\n",
            "routes.py": "def health():\n    return {'ok': True}\n",
        }
        scanned = _scan_dir(repo_dir, files)
        secret_token = "AIzaSyFakeTestKeyDoNotUse12345678901234"
        embedder = _FakeEmbeddingService(
            fail_all_exc=RuntimeError(f"HTTP 429 Too Many Requests for key {secret_token}")
        )
        indexer = IncrementalIndexer(db_session=session_factory, embedding_service=embedder)

        with pytest.raises(IndexingError) as exc_info:
            await indexer.sync(repository_id=repo_id, scanned_files=scanned, root_path=str(repo_dir))

        err = exc_info.value
        assert "429" in str(err)
        assert secret_token not in str(err)
        assert err.stats["files_scanned"] == 2
        assert err.stats["files_indexable"] == 2
        assert err.stats["files_chunked"] == 2
        assert err.stats["files_embedded"] == 0
        assert err.stats["files_persisted"] == 0
        assert err.stats["indexed"] == 0
        assert err.stats["files_failed"] == 2
        assert err.stats["embedding_failed"] == 2
        assert err.stats["chunks_generated"] >= 2
        assert err.stats["chunks_embedded"] == 0
        assert err.stats["chunks_persisted"] == 0
        assert err.stats["chunks_failed"] == err.stats["chunks_generated"]

        with session_factory() as db:
            row = db.execute(
                text(
                    "SELECT sync_status, active_index_generation, last_sync_error "
                    "FROM repositories WHERE id = :rid"
                ),
                {"rid": repo_id.hex},
            ).fetchone()
            assert row is not None
            assert row[0] == "FAILED"
            assert isinstance(row[1], str) and row[1].startswith("syncing_") and row[1] != "gen_0"
            assert row[2] is not None and "429" in row[2]
            assert secret_token not in row[2]

            # Must NOT persist chunkless repository_files rows on embedding failure
            file_rows = db.execute(
                text("SELECT COUNT(*) FROM repository_files WHERE repository_id = :rid"),
                {"rid": repo_id.hex},
            ).scalar()
            chunk_rows = db.execute(
                text("SELECT COUNT(*) FROM code_chunks WHERE repository_id = :rid"),
                {"rid": repo_id.hex},
            ).scalar()
            assert file_rows == 0
            assert chunk_rows == 0
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_phase1_partial_embedding_failure_persists_valid_only_and_fails_sync(tmp_path: Path) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            _, _, repo, _ = _seed_repo_entities(db)
            repo_id = repo.id

        repo_dir = tmp_path / "repo_partial"
        files = {
            "good.py": "def healthy_func():\n    return 200\n",
            "bad.py": "def broken_embed_target():\n    return 429\n",
        }
        scanned = _scan_dir(repo_dir, files)
        embedder = _FakeEmbeddingService(
            fail_substring="broken_embed_target",
            fail_substring_exc=RuntimeError("HTTP 429 Too Many Requests: upstream exhausted"),
        )
        indexer = IncrementalIndexer(db_session=session_factory, embedding_service=embedder)

        with pytest.raises(IndexingError) as exc_info:
            await indexer.sync(repository_id=repo_id, scanned_files=scanned, root_path=str(repo_dir))

        stats = exc_info.value.stats
        assert stats["files_scanned"] == 2
        assert stats["files_indexable"] == 2
        assert stats["files_chunked"] == 2
        assert stats["files_embedded"] == 1
        assert stats["files_persisted"] == 1
        assert stats["indexed"] == 1
        assert stats["files_failed"] == 1
        assert stats["embedding_failed"] == 1
        assert stats["chunks_persisted"] >= 1
        assert stats["chunks_failed"] >= 1
        assert stats["chunks_persisted"] + stats["chunks_failed"] == stats["chunks_generated"]

        with session_factory() as db:
            status_val = db.execute(
                text("SELECT sync_status FROM repositories WHERE id = :rid"),
                {"rid": repo_id.hex},
            ).scalar()
            assert status_val == "FAILED"

            persisted_paths = [
                r[0]
                for r in db.execute(
                    text("SELECT path FROM repository_files WHERE repository_id = :rid"),
                    {"rid": repo_id.hex},
                ).fetchall()
            ]
            assert persisted_paths == ["good.py"]

            chunk_contents = [
                r[0]
                for r in db.execute(
                    text("SELECT content FROM code_chunks WHERE repository_id = :rid"),
                    {"rid": repo_id.hex},
                ).fetchall()
            ]
            assert any("healthy_func" in c for c in chunk_contents)
            assert not any("broken_embed_target" in c for c in chunk_contents)
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_phase1_chunk_persistence_failure_rolls_back_batch_and_fails_sync(tmp_path: Path) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            _, _, repo, _ = _seed_repo_entities(db)
            repo_id = repo.id

        repo_dir = tmp_path / "repo_db_fail"
        files = {
            "service.py": "def run_service():\n    return 'ok'\n",
            "worker.py": "def run_worker():\n    return 'done'\n",
        }
        scanned = _scan_dir(repo_dir, files)
        embedder = _FakeEmbeddingService()
        indexer = IncrementalIndexer(db_session=session_factory, embedding_service=embedder)

        def fail_chunk_insert(conn, cursor, statement, parameters, context, executemany):
            if "INSERT INTO code_chunks" in statement:
                raise RuntimeError("disk full while writing code_chunks")

        event.listen(engine, "before_cursor_execute", fail_chunk_insert)
        try:
            with pytest.raises(IndexingError) as exc_info:
                await indexer.sync(repository_id=repo_id, scanned_files=scanned, root_path=str(repo_dir))
        finally:
            event.remove(engine, "before_cursor_execute", fail_chunk_insert)

        err = exc_info.value
        assert "Chunk persistence failed" in str(err)
        assert err.stats["files_scanned"] == 2
        assert err.stats["files_indexable"] == 2
        assert err.stats["files_chunked"] == 2
        assert err.stats["files_embedded"] == 2
        assert err.stats["files_persisted"] == 0
        assert err.stats["files_failed"] == 2
        assert err.stats["chunks_persisted"] == 0
        assert err.stats["chunks_failed"] == err.stats["chunks_generated"]
        assert err.stats["chunk_persistence_failed"] == err.stats["chunks_generated"]

        with session_factory() as db:
            row = db.execute(
                text("SELECT sync_status, last_sync_error FROM repositories WHERE id = :rid"),
                {"rid": repo_id.hex},
            ).fetchone()
            assert row is not None
            assert row[0] == "FAILED"
            assert row[1] is not None and "Chunk persistence failed" in row[1]

            # Savepoint rollback must prevent orphan repository_files or code_symbols
            assert db.execute(
                text("SELECT COUNT(*) FROM repository_files WHERE repository_id = :rid"),
                {"rid": repo_id.hex},
            ).scalar() == 0
            assert db.execute(
                text("SELECT COUNT(*) FROM code_symbols WHERE repository_id = :rid"),
                {"rid": repo_id.hex},
            ).scalar() == 0
            assert db.execute(
                text("SELECT COUNT(*) FROM code_chunks WHERE repository_id = :rid"),
                {"rid": repo_id.hex},
            ).scalar() == 0
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_phase1_zero_indexable_files_completes_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            _, _, repo_empty, _ = _seed_repo_entities(db)
            _, _, repo_blank, _ = _seed_repo_entities(db)
            user_w, _, repo_w, job_w = _seed_repo_entities(db)
            repo_empty_id = repo_empty.id
            repo_blank_id = repo_blank.id
            user_w_id, repo_w_id, job_w_id = user_w.id, repo_w.id, job_w.id

        embedder = _FakeEmbeddingService(
            fail_all_exc=RuntimeError("Should not fail empty repo when no chunks exist")
        )
        indexer = IncrementalIndexer(db_session=session_factory, embedding_service=embedder)

        # Case A: 0 scanned files
        stats_a = await indexer.sync(repository_id=repo_empty_id, scanned_files=[], root_path=str(tmp_path))
        assert stats_a["files_scanned"] == 0
        assert stats_a["files_indexable"] == 0
        assert stats_a["files_failed"] == 0
        assert stats_a["chunks_generated"] == 0
        assert stats_a["chunks_persisted"] == 0

        # Case B: scanned files exist, but are empty/whitespace-only
        blank_dir = tmp_path / "blank_repo"
        blank_scanned = _scan_dir(blank_dir, {"empty.py": "", "whitespace.py": "   \n\t\n"})
        stats_b = await indexer.sync(
            repository_id=repo_blank_id,
            scanned_files=blank_scanned,
            root_path=str(blank_dir),
        )
        assert stats_b["files_scanned"] == 2
        assert stats_b["files_indexable"] == 0
        assert stats_b["files_failed"] == 0
        assert stats_b["chunks_generated"] == 0
        assert stats_b["chunks_persisted"] == 0

        with session_factory() as db:
            assert db.execute(
                text("SELECT sync_status FROM repositories WHERE id = :rid"),
                {"rid": repo_empty_id.hex},
            ).scalar() == "SYNCED"
            assert db.execute(
                text("SELECT sync_status FROM repositories WHERE id = :rid"),
                {"rid": repo_blank_id.hex},
            ).scalar() == "SYNCED"

        # Case C: End-to-end sync_worker with zero indexable files completes as COMPLETED/SYNCED
        provider = _FakeProviderForWorker()
        _patch_sync_worker_deps(monkeypatch, session_factory=session_factory, provider=provider, tmp_path=tmp_path)
        gh = _FakeGitHubService({"README.md": "   \n", ".gitkeep": ""}, head_sha="empty-sha-001")

        ok = await sync_worker.process_sync_job(
            job_id=job_w_id,
            repository_id=repo_w_id,
            user_id=user_w_id,
            github_service=gh,
            target_commit_sha="empty-sha-001",
        )
        assert ok is True
        with session_factory() as db:
            refreshed_repo = db.get(Repository, repo_w_id)
            refreshed_job = db.get(SyncJob, job_w_id)
            assert refreshed_repo is not None and refreshed_job is not None
            assert refreshed_repo.sync_status == SyncStatus.SYNCED
            assert refreshed_repo.last_sync_error is None
            assert refreshed_job.status == SyncJobStatus.COMPLETED
            assert refreshed_job.error_message is None
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_phase1_retry_recovers_missing_chunks_even_with_stale_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        # Subcase A: IncrementalIndexer retry after partial embedding failure
        with session_factory() as db:
            _, _, repo, _ = _seed_repo_entities(db)
            repo_id = repo.id

        repo_dir = tmp_path / "repo_retry"
        files = {
            "good.py": "def alpha():\n    return 1\n",
            "bad.py": "def beta_needs_retry():\n    return 2\n",
        }
        scanned = _scan_dir(repo_dir, files)
        failing_embedder = _FakeEmbeddingService(fail_substring="beta_needs_retry")
        indexer1 = IncrementalIndexer(db_session=session_factory, embedding_service=failing_embedder)
        with pytest.raises(IndexingError):
            await indexer1.sync(repository_id=repo_id, scanned_files=scanned, root_path=str(repo_dir))

        healthy_embedder = _FakeEmbeddingService()
        indexer2 = IncrementalIndexer(db_session=session_factory, embedding_service=healthy_embedder)
        retry_stats = await indexer2.sync(repository_id=repo_id, scanned_files=scanned, root_path=str(repo_dir))
        assert retry_stats["files_skipped"] == 1
        assert retry_stats["files_persisted"] == 1
        assert retry_stats["indexed"] == 1
        assert retry_stats["files_failed"] == 0

        with session_factory() as db:
            row = db.execute(
                text("SELECT sync_status, last_sync_error FROM repositories WHERE id = :rid"),
                {"rid": repo_id.hex},
            ).fetchone()
            assert row == ("SYNCED", None)
            chunk_cnt = db.execute(
                text("SELECT COUNT(*) FROM code_chunks WHERE repository_id = :rid"),
                {"rid": repo_id.hex},
            ).scalar()
            assert chunk_cnt >= 2

        # Subcase B: Stale repository_files row (matching content_hash + 0 code_chunks) & stale commit SHA
        assert should_reindex("const x = 1;", hashlib.sha256(b"const x = 1;").hexdigest(), has_persisted_chunks=False) is True
        assert should_reindex("const x = 1;", hashlib.sha256(b"const x = 1;").hexdigest(), has_persisted_chunks=True) is False

        target_sha = "stale-commit-sha-999"
        server_js_src = "const express = require('express');\nfunction start() { return 3000; }\nmodule.exports = { start };\n"
        stale_hash = hashlib.sha256(server_js_src.encode("utf-8")).hexdigest()

        with session_factory() as db:
            user_s, _, repo_s, job_s = _seed_repo_entities(
                db,
                sync_status=SyncStatus.SYNCED,
                last_indexed_commit_sha=target_sha,
                file_count=1,
                chunk_count=0,
            )
            stale_file_id = uuid4()
            db.add(
                RepositoryFile(
                    id=stale_file_id,
                    repository_id=repo_s.id,
                    path="my-react-app/src/server/server.js",
                    language="javascript",
                    size_bytes=len(server_js_src.encode("utf-8")),
                    line_count=3,
                    content_hash=stale_hash,
                )
            )
            db.commit()
            user_s_id, repo_s_id, job_s_id = user_s.id, repo_s.id, job_s.id

        provider = _FakeProviderForWorker()
        _patch_sync_worker_deps(monkeypatch, session_factory=session_factory, provider=provider, tmp_path=tmp_path)
        gh = _FakeGitHubService({"my-react-app/src/server/server.js": server_js_src}, head_sha=target_sha)

        recovered = await sync_worker.process_sync_job(
            job_id=job_s_id,
            repository_id=repo_s_id,
            user_id=user_s_id,
            github_service=gh,
            target_commit_sha=target_sha,
        )
        assert recovered is True

        with session_factory() as db:
            refreshed_repo = db.get(Repository, repo_s_id)
            refreshed_job = db.get(SyncJob, job_s_id)
            assert refreshed_repo is not None and refreshed_job is not None
            assert refreshed_repo.sync_status == SyncStatus.SYNCED
            assert refreshed_repo.chunk_count >= 1
            assert refreshed_job.status == SyncJobStatus.COMPLETED
            assert refreshed_job.stats["files_persisted"] == 1
            assert refreshed_job.stats["chunks_persisted"] >= 1
            recovered_chunks = db.execute(
                text("SELECT content FROM code_chunks WHERE repository_id = :rid"),
                {"rid": repo_s_id.hex},
            ).fetchall()
            assert any("express" in r[0] for r in recovered_chunks)

        # Subcase C: Prior FAILED status must never be skipped even when last_indexed_commit_sha == target_sha
        with session_factory() as db:
            user_f, _, repo_f, job_f = _seed_repo_entities(
                db,
                sync_status=SyncStatus.FAILED,
                last_indexed_commit_sha="retry-failed-sha",
                file_count=1,
                chunk_count=1,
            )
            repo_f.last_sync_error = "Prior 429 rate limit"
            db.commit()
            user_f_id, repo_f_id, job_f_id = user_f.id, repo_f.id, job_f.id

        gh_f = _FakeGitHubService({"recovered.py": "def ok():\n    return True\n"}, head_sha="retry-failed-sha")
        retried = await sync_worker.process_sync_job(
            job_id=job_f_id,
            repository_id=repo_f_id,
            user_id=user_f_id,
            github_service=gh_f,
            target_commit_sha="retry-failed-sha",
        )
        assert retried is True
        with session_factory() as db:
            refreshed_repo = db.get(Repository, repo_f_id)
            refreshed_job = db.get(SyncJob, job_f_id)
            assert refreshed_repo is not None and refreshed_job is not None
            assert refreshed_repo.sync_status == SyncStatus.SYNCED
            assert refreshed_repo.last_sync_error is None
            assert refreshed_repo.chunk_count >= 1
            assert refreshed_job.status == SyncJobStatus.COMPLETED
            assert refreshed_job.stats["files_persisted"] == 1
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_phase1_sync_worker_repo_and_job_status_consistency_on_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        # Scenario 1: HTTP 429 embedding failure through full process_sync_job (>512 char error truncation & commit guard)
        with session_factory() as db:
            user1, _, repo1, job1 = _seed_repo_entities(db, last_indexed_commit_sha="previous-good-sha")
            u1_id, r1_id, j1_id = user1.id, repo1.id, job1.id

        long_detail = "HTTP 429 Too Many Requests: quota exhausted - " + ("retry-after-60s " * 45)
        provider_429 = _FakeProviderForWorker(fail_all_exc=RuntimeError(long_detail))
        _patch_sync_worker_deps(monkeypatch, session_factory=session_factory, provider=provider_429, tmp_path=tmp_path)
        gh1 = _FakeGitHubService(
            {"main.py": "def main():\n    return 'hi'\n"},
            head_sha="failed-commit-sha-429",
        )

        res1 = await sync_worker.process_sync_job(
            job_id=j1_id,
            repository_id=r1_id,
            user_id=u1_id,
            github_service=gh1,
            target_commit_sha="failed-commit-sha-429",
        )
        assert res1 is False

        with session_factory() as db:
            repo = db.get(Repository, r1_id)
            job = db.get(SyncJob, j1_id)
            assert repo is not None and job is not None
            assert job.status == SyncJobStatus.FAILED
            assert job.stage == SyncJobStage.FAILED.value
            assert job.error_message is not None and "429" in job.error_message
            assert job.stats is not None
            assert job.stats["files_scanned"] == 1
            assert job.stats["files_chunked"] == 1
            assert job.stats["files_failed"] == 1
            assert job.stats["chunks_persisted"] == 0
            assert job.stats["embedding_failed"] == 1
            assert repo.sync_status == SyncStatus.FAILED
            assert repo.last_sync_error is not None
            assert len(repo.last_sync_error) <= 512
            assert repo.last_indexed_commit_sha == "previous-good-sha"
            assert repo.chunk_count == 0
            assert repo.file_count == 0

        # Scenario 2: Chunk persistence failure through process_sync_job
        with session_factory() as db:
            user2, _, repo2, job2 = _seed_repo_entities(db)
            u2_id, r2_id, j2_id = user2.id, repo2.id, job2.id

        provider_ok = _FakeProviderForWorker()
        _patch_sync_worker_deps(monkeypatch, session_factory=session_factory, provider=provider_ok, tmp_path=tmp_path)
        gh2 = _FakeGitHubService({"api.py": "def endpoint():\n    return 200\n"}, head_sha="db-fail-sha")

        def fail_chunks(conn, cursor, statement, parameters, context, executemany):
            if "INSERT INTO code_chunks" in statement:
                raise RuntimeError("pgvector write timeout")

        event.listen(engine, "before_cursor_execute", fail_chunks)
        try:
            res2 = await sync_worker.process_sync_job(
                job_id=j2_id,
                repository_id=r2_id,
                user_id=u2_id,
                github_service=gh2,
                target_commit_sha="db-fail-sha",
            )
        finally:
            event.remove(engine, "before_cursor_execute", fail_chunks)

        assert res2 is False
        with session_factory() as db:
            repo = db.get(Repository, r2_id)
            job = db.get(SyncJob, j2_id)
            assert repo is not None and job is not None
            assert job.status == SyncJobStatus.FAILED
            assert repo.sync_status == SyncStatus.FAILED
            assert job.error_message is not None and "Chunk persistence failed" in job.error_message
            assert job.stats is not None and job.stats["chunk_persistence_failed"] >= 1
            assert repo.chunk_count == 0
            assert repo.file_count == 0

        # Scenario 3: Defense-in-depth Step 9 gate catches incomplete stats dict even if IncrementalIndexer.sync returns instead of raising
        with session_factory() as db:
            user3, _, repo3, job3 = _seed_repo_entities(db)
            u3_id, r3_id, j3_id = user3.id, repo3.id, job3.id

        class _MockLeakyIndexer:
            def __init__(self, **kwargs: Any) -> None:
                pass

            async def sync(self, **kwargs: Any) -> dict[str, int]:
                return {
                    "indexed": 0,
                    "skipped": 0,
                    "reconciled_removed": 0,
                    "graph_edges": 0,
                    "files_chunked": 1,
                    "chunks_generated": 2,
                    "chunks_persisted": 0,
                    "files_failed": 1,
                    "chunks_failed": 2,
                    "embedding_failed": 1,
                }

        monkeypatch.setattr(sync_worker, "IncrementalIndexer", _MockLeakyIndexer)
        res3 = await sync_worker.process_sync_job(
            job_id=j3_id,
            repository_id=r3_id,
            user_id=u3_id,
            github_service=gh2,
            target_commit_sha="leaky-sha",
        )
        assert res3 is False
        with session_factory() as db:
            repo = db.get(Repository, r3_id)
            job = db.get(SyncJob, j3_id)
            assert repo is not None and job is not None
            assert job.status == SyncJobStatus.FAILED
            assert repo.sync_status == SyncStatus.FAILED
            assert job.error_message is not None and "Indexing incomplete" in job.error_message
            assert repo.last_indexed_commit_sha is None
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_phase2_update_repository_sync_status_propagates_non_schema_errors() -> None:
    """_update_repository_sync_status propagates non-schema DB failures rather than masking them."""
    class _BrokenSession:
        async def execute(self, *_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("primary database connection lost")

        async def commit(self) -> None:
            return None

    indexer = IncrementalIndexer(db_session=_BrokenSession(), embedding_service=_FakeEmbeddingService())
    with pytest.raises(RuntimeError, match="connection lost"):
        await indexer._update_repository_sync_status(
            session=_BrokenSession(),
            repository_id=uuid4(),
            sync_status="SYNCING",
            active_index_generation="syncing_test_1",
        )


@pytest.mark.asyncio
async def test_phase2_sync_worker_refuses_without_lock_and_survives_cache_invalidation_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """process_sync_job refuses DB mutation without Redis lock and keeps SYNCED if cache flush fails."""
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, _, repo, job = _seed_repo_entities(db, sync_status=SyncStatus.NOT_SYNCED)
            u_id, r_id, j_id = user.id, repo.id, job.id

        provider = _FakeProviderForWorker()
        _patch_sync_worker_deps(monkeypatch, session_factory=session_factory, provider=provider, tmp_path=tmp_path)
        gh = _FakeGitHubService({"app.py": "def run():\n    return 42\n"}, head_sha="lock-test-sha")

        # 1. Missing Redis refuses cleanly before any DB mutation or indexing
        monkeypatch.setattr(sync_worker, "get_redis_async", AsyncMock(return_value=None))
        sync_spy = AsyncMock()
        monkeypatch.setattr(sync_worker, "IncrementalIndexer", lambda **_kw: type("S", (), {"sync": sync_spy})())
        with pytest.raises(RuntimeError, match="exclusive sync lock"):
            await sync_worker.process_sync_job(
                job_id=j_id,
                repository_id=r_id,
                user_id=u_id,
                github_service=gh,
                target_commit_sha="lock-test-sha",
            )
        assert sync_spy.await_count == 0
        with session_factory() as db:
            repo_row = db.get(Repository, r_id)
            assert repo_row is not None
            assert repo_row.sync_status == SyncStatus.NOT_SYNCED

        # 2. Post-commit cache invalidation outage keeps SYNCED + published generation
        monkeypatch.undo()
        with session_factory() as db:
            user2, _, repo2, job2 = _seed_repo_entities(db, sync_status=SyncStatus.NOT_SYNCED)
            u2_id, r2_id, j2_id = user2.id, repo2.id, job2.id

        _patch_sync_worker_deps(monkeypatch, session_factory=session_factory, provider=provider, tmp_path=tmp_path)

        async def _broken_invalidate(*_args: Any, **_kwargs: Any) -> int:
            raise RuntimeError("redis flush timeout")

        monkeypatch.setattr("ai.retrieval.cache.TwoLevelRetrievalCache.invalidate_repository", _broken_invalidate)
        ok_cache_err = await sync_worker.process_sync_job(
            job_id=j2_id,
            repository_id=r2_id,
            user_id=u2_id,
            github_service=gh,
            target_commit_sha="cache-outage-sha",
        )
        assert ok_cache_err is True
        with session_factory() as db:
            repo2_row = db.get(Repository, r2_id)
            job2_row = db.get(SyncJob, j2_id)
            assert repo2_row is not None and job2_row is not None
            assert repo2_row.sync_status == SyncStatus.SYNCED
            assert isinstance(repo2_row.active_index_generation, str) and bool(repo2_row.active_index_generation)
            assert job2_row.status == SyncJobStatus.COMPLETED
    finally:
        engine.dispose()
