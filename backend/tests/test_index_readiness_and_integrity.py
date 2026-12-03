"""Regression tests for IndexReadiness contract (SYNC-005) and Indexer integrity (SYNC-004, SYNC-017)."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from app.core.database import Base
from app.models.code_chunk import CodeChunk
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.models.sync_job import SyncJobStatus
from app.models.user import User
from app.repositories.repository_repository import RepositoryRepository
from app.schemas.repository import RepositoryResponse
from app.services.index_readiness import (
    IndexReadiness,
    compute_index_readiness,
    get_repository_index_readiness,
    get_repository_index_readiness_async,
)
from indexer.incremental import IncrementalIndexer, IndexingError, should_reindex
from scanner.walker import FileWalker
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool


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


def _deterministic_vec(seed: float = 0.5, dim: int = 768) -> list[float]:
    val = (1.0 / (dim ** 0.5)) * (1.0 if seed >= 0 else -1.0)
    return [val] * dim


class _HealthyEmbeddingService:
    dimensions = 768
    model_name = "jina-embeddings-v2-base-code"
    profile_version = "jina-code-v1"

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [_deterministic_vec(float(i + 1)) for i in range(len(texts))]

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return await self.embed_documents(texts)


def _seed_user_and_repo(
    db: Session,
    *,
    sync_status: SyncStatus = SyncStatus.SYNCING,
    file_count: int = 0,
    chunk_count: int = 0,
    last_sync_error: str | None = None,
) -> tuple[User, Repository]:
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
        file_count=file_count,
        chunk_count=chunk_count,
        last_sync_error=last_sync_error,
    )
    db.add_all([user, inst, repo])
    db.commit()
    return user, repo


# ---------------------------------------------------------------------------
# SYNC-005: IndexReadiness contract & schema tests
# ---------------------------------------------------------------------------


def test_compute_index_readiness_all_states_and_precedence() -> None:
    ready = compute_index_readiness(
        sync_status=SyncStatus.SYNCED,
        file_count=3,
        chunk_count=12,
        files_with_chunks_count=3,
    )
    assert ready.status == IndexReadiness.READY
    assert ready.is_ready is True
    assert ready.has_any_chunks is True

    empty_zero_chunks = compute_index_readiness(
        sync_status="SYNCED",
        file_count=4,
        chunk_count=0,
    )
    assert empty_zero_chunks.status == IndexReadiness.EMPTY
    assert empty_zero_chunks.is_ready is False
    assert empty_zero_chunks.has_any_chunks is False
    assert "0 persisted code chunks" in empty_zero_chunks.reason

    empty_zero_files = compute_index_readiness(
        sync_status=SyncStatus.SYNCED,
        file_count=0,
        chunk_count=0,
    )
    assert empty_zero_files.status == IndexReadiness.EMPTY
    assert empty_zero_files.is_ready is False
    assert "no indexable source files" in empty_zero_files.reason

    partial_synced = compute_index_readiness(
        sync_status=SyncStatus.SYNCED,
        file_count=5,
        chunk_count=6,
        files_with_chunks_count=3,
    )
    assert partial_synced.status == IndexReadiness.PARTIAL
    assert partial_synced.is_ready is False
    assert partial_synced.has_any_chunks is True
    assert "3/5" in partial_synced.reason

    partial_syncing = compute_index_readiness(
        sync_status=SyncStatus.SYNCING,
        file_count=5,
        chunk_count=2,
    )
    assert partial_syncing.status == IndexReadiness.PARTIAL
    assert partial_syncing.is_ready is False
    assert partial_syncing.has_any_chunks is True

    not_indexed_syncing = compute_index_readiness(
        sync_status=SyncStatus.SYNCING,
        file_count=0,
        chunk_count=0,
    )
    assert not_indexed_syncing.status == IndexReadiness.NOT_INDEXED
    assert not_indexed_syncing.is_ready is False
    assert not_indexed_syncing.has_any_chunks is False

    not_indexed_fresh = compute_index_readiness(
        sync_status=SyncStatus.NOT_SYNCED,
        file_count=0,
        chunk_count=0,
    )
    assert not_indexed_fresh.status == IndexReadiness.NOT_INDEXED

    partial_not_synced = compute_index_readiness(
        sync_status=SyncStatus.NOT_SYNCED,
        file_count=2,
        chunk_count=1,
    )
    assert partial_not_synced.status == IndexReadiness.PARTIAL

    failed_no_chunks = compute_index_readiness(
        sync_status=SyncStatus.FAILED,
        file_count=2,
        chunk_count=0,
        last_sync_error="Jina 429 quota exceeded",
    )
    assert failed_no_chunks.status == IndexReadiness.FAILED
    assert failed_no_chunks.is_ready is False
    assert failed_no_chunks.has_any_chunks is False
    assert failed_no_chunks.reason == "Jina 429 quota exceeded"

    failed_partial = compute_index_readiness(
        sync_status=SyncStatus.FAILED,
        file_count=2,
        chunk_count=3,
        last_sync_error="Partial failure",
    )
    assert failed_partial.status == IndexReadiness.PARTIAL
    assert failed_partial.has_any_chunks is True


@pytest.mark.asyncio
async def test_get_repository_index_readiness_sync_and_async_live_counts() -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            _, repo = _seed_user_and_repo(
                db,
                sync_status=SyncStatus.SYNCED,
                file_count=2,
                chunk_count=10,  # stale denormalized count
            )
            f1 = RepositoryFile(
                id=uuid4(),
                repository_id=repo.id,
                path="a.py",
                language="python",
                size_bytes=10,
                line_count=1,
                content_hash="h1",
            )
            f2 = RepositoryFile(
                id=uuid4(),
                repository_id=repo.id,
                path="b.py",
                language="python",
                size_bytes=10,
                line_count=1,
                content_hash="h2",
            )
            db.add_all([f1, f2])
            db.commit()

            # Cached counts say READY, but live DB has 0 chunks -> EMPTY
            cached_report = get_repository_index_readiness(db, repo, use_live_counts=False)
            assert cached_report.status == IndexReadiness.READY

            live_empty = get_repository_index_readiness(db, repo.id, use_live_counts=True)
            assert live_empty.status == IndexReadiness.EMPTY
            assert live_empty.file_count == 2
            assert live_empty.chunk_count == 0

            # Add chunk for 1 of 2 files -> PARTIAL
            db.add(
                CodeChunk(
                    id=uuid4(),
                    repository_id=repo.id,
                    file_id=f1.id,
                    content="def a(): pass",
                    token_count=4,
                    embedding=_deterministic_vec(1.0),
                    start_line=1,
                    end_line=1,
                    content_hash="c1",
                )
            )
            db.commit()

            live_partial = await get_repository_index_readiness_async(db, repo.id)
            assert live_partial.status == IndexReadiness.PARTIAL
            assert live_partial.files_with_chunks_count == 1
            assert live_partial.file_count == 2

            # Add chunk for 2nd file -> READY
            db.add(
                CodeChunk(
                    id=uuid4(),
                    repository_id=repo.id,
                    file_id=f2.id,
                    content="def b(): pass",
                    token_count=4,
                    embedding=_deterministic_vec(2.0),
                    start_line=1,
                    end_line=1,
                    content_hash="c2",
                )
            )
            db.commit()

            live_ready = await get_repository_index_readiness_async(db, repo.id)
            assert live_ready.status == IndexReadiness.READY
            assert live_ready.is_ready is True
            assert live_ready.files_with_chunks_count == 2
            assert live_ready.chunk_count == 2

            missing = await get_repository_index_readiness_async(db, uuid4())
            assert missing.status == IndexReadiness.NOT_INDEXED
            assert missing.is_ready is False
    finally:
        engine.dispose()


def test_repository_response_schema_index_status_defaults_and_compatibility() -> None:
    base_kwargs = {
        "id": str(uuid4()),
        "github_repo_id": "12345",
        "owner": "acme",
        "name": "demo",
        "full_name": "acme/demo",
        "default_branch": "main",
        "language": "Python",
        "sync_status": "SYNCED",
        "last_synced_at": None,
    }
    default_resp = RepositoryResponse(**base_kwargs)
    assert default_resp.sync_status == "SYNCED"
    assert default_resp.index_status == "NOT_INDEXED"
    assert default_resp.index_readiness_reason is None

    empty_resp = RepositoryResponse(
        **base_kwargs,
        index_status="EMPTY",
        index_readiness_reason="Repository has 0 persisted code chunks and requires re-indexing.",
    )
    assert empty_resp.index_status == "EMPTY"
    assert "0 persisted code chunks" in (empty_resp.index_readiness_reason or "")


# ---------------------------------------------------------------------------
# SYNC-004 & SYNC-017: Indexer integrity tests
# ---------------------------------------------------------------------------


def test_should_reindex_preserves_none_behavior_for_direct_callers() -> None:
    content = "def hello(): return 1\n"
    h = hashlib.sha256(content.encode("utf-8")).hexdigest()
    assert should_reindex(content, h, has_persisted_chunks=None) is False
    assert should_reindex(content, h, has_persisted_chunks=True) is False
    assert should_reindex(content, h, has_persisted_chunks=False) is True


@pytest.mark.asyncio
async def test_chunk_inspection_failure_logs_warning_and_fails_closed(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        repo_dir = tmp_path / "repo_inspect_err"
        repo_dir.mkdir(parents=True, exist_ok=True)
        src = "def alpha():\n    return 1\n"
        (repo_dir / "alpha.py").write_text(src, encoding="utf-8")
        scanned = FileWalker().walk(str(repo_dir))

        with session_factory() as db:
            _, repo = _seed_user_and_repo(db, sync_status=SyncStatus.SYNCING)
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

        def fail_chunk_inspection(conn, cursor, statement, parameters, context, executemany):
            if "FROM code_chunks" in statement and "GROUP BY file_id" in statement:
                raise RuntimeError("simulated code_chunks inspection outage")

        indexer = IncrementalIndexer(
            db_session=session_factory,
            embedding_service=_HealthyEmbeddingService(),
        )
        caplog.set_level(logging.WARNING)
        event.listen(engine, "before_cursor_execute", fail_chunk_inspection)
        try:
            with pytest.raises(IndexingError, match="Chunk inspection failed"):
                await indexer.sync(
                    repository_id=repo_id,
                    scanned_files=scanned,
                    root_path=str(repo_dir),
                )
        finally:
            event.remove(engine, "before_cursor_execute", fail_chunk_inspection)

        assert any(
            rec.levelno >= logging.WARNING and str(repo_id) in rec.getMessage()
            for rec in caplog.records
        )

        with session_factory() as db:
            refreshed = db.get(Repository, repo_id)
            assert refreshed is not None
            assert refreshed.sync_status == SyncStatus.FAILED
            assert refreshed.last_sync_error is not None
            assert "Chunk inspection failed" in refreshed.last_sync_error
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_post_persist_zero_chunk_verification_fails_closed(tmp_path: Path) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        repo_dir = tmp_path / "repo_post_verify"
        repo_dir.mkdir(parents=True, exist_ok=True)
        (repo_dir / "mod.py").write_text("def mod():\n    return 42\n", encoding="utf-8")
        scanned = FileWalker().walk(str(repo_dir))

        with session_factory() as db:
            _, repo = _seed_user_and_repo(db, sync_status=SyncStatus.SYNCING)
            repo_id = repo.id

        indexer = IncrementalIndexer(
            db_session=session_factory,
            embedding_service=_HealthyEmbeddingService(),
        )

        orig_execute = indexer._execute

        async def _zero_count_execute(stmt: Any, params: dict[str, Any] | None = None, sess: Any = None) -> Any:
            if "SELECT COUNT(*) FROM code_chunks" in str(stmt):
                class _ZeroRes:
                    def scalar(self) -> int:
                        return 0
                return _ZeroRes()
            return await orig_execute(stmt, params, sess=sess)

        with patch.object(indexer, "_execute", side_effect=_zero_count_execute), pytest.raises(IndexingError):
            await indexer.sync(
                repository_id=repo_id,
                scanned_files=scanned,
                root_path=str(repo_dir),
            )

        with session_factory() as db:
            refreshed = db.get(Repository, repo_id)
            assert refreshed is not None
            assert refreshed.sync_status == SyncStatus.FAILED
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_missing_or_empty_vector_fails_closed_when_embedding_service_present(
    tmp_path: Path,
) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        repo_dir = tmp_path / "repo_zero_vec"
        repo_dir.mkdir(parents=True, exist_ok=True)
        (repo_dir / "bad_vec.py").write_text("def x():\n    return 1\n", encoding="utf-8")
        scanned = FileWalker().walk(str(repo_dir))

        with session_factory() as db:
            _, repo = _seed_user_and_repo(db, sync_status=SyncStatus.SYNCING)
            repo_id = repo.id

        class _NoneVectorEmbeddingService:
            dimensions = 768
            model_name = "jina-embeddings-v2-base-code"
            profile_version = "jina-code-v1"

            async def embed_documents(self, texts: list[str]) -> list[Any]:
                return [None for _ in texts]

            async def embed_batch(self, texts: list[str]) -> list[Any]:
                return [None for _ in texts]

        indexer = IncrementalIndexer(
            db_session=session_factory,
            embedding_service=_NoneVectorEmbeddingService(),
        )

        with pytest.raises(IndexingError) as exc_info:
            await indexer.sync(
                repository_id=repo_id,
                scanned_files=scanned,
                root_path=str(repo_dir),
            )

        assert exc_info.value.stats["embedding_failed"] >= 1

        with session_factory() as db:
            refreshed = db.get(Repository, repo_id)
            assert refreshed is not None
            assert refreshed.sync_status == SyncStatus.FAILED
            chunk_cnt = db.execute(
                text("SELECT COUNT(*) FROM code_chunks WHERE repository_id = :rid"),
                {"rid": repo_id.hex},
            ).scalar()
            assert chunk_cnt == 0
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_unit_test_mode_without_embedding_service_still_allows_placeholder_vectors(
    tmp_path: Path,
) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        repo_dir = tmp_path / "repo_no_embedder"
        repo_dir.mkdir(parents=True, exist_ok=True)
        (repo_dir / "helper.py").write_text("def helper():\n    return 'ok'\n", encoding="utf-8")
        scanned = FileWalker().walk(str(repo_dir))

        with session_factory() as db:
            _, repo = _seed_user_and_repo(db, sync_status=SyncStatus.SYNCING)
            repo_id = repo.id

        indexer = IncrementalIndexer(db_session=session_factory, embedding_service=None)
        stats = await indexer.sync(
            repository_id=repo_id,
            scanned_files=scanned,
            root_path=str(repo_dir),
        )
        assert stats["chunks_persisted"] >= 1

        with session_factory() as db:
            refreshed = db.get(Repository, repo_id)
            assert refreshed is not None
            assert refreshed.sync_status == SyncStatus.SYNCED
    finally:
        engine.dispose()


def test_create_sync_job_and_mark_syncing_is_atomic() -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, repo = _seed_user_and_repo(db, sync_status=SyncStatus.NOT_SYNCED)
            repo_repo = RepositoryRepository(db)
            job = repo_repo.create_sync_job_and_mark_syncing(
                repo.id,
                user.id,
                commit_sha="abc123def",
            )
            assert job.status == SyncJobStatus.QUEUED
            assert job.commit_sha == "abc123def"
            refreshed = repo_repo.get_by_id(repo.id)
            assert refreshed is not None
            assert refreshed.sync_status == SyncStatus.SYNCING
    finally:
        engine.dispose()
