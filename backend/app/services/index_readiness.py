"""Canonical repository index-readiness contract and computation helpers (SYNC-005)."""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from enum import Enum
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.database import run_db
from app.models.code_chunk import CodeChunk
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile


class IndexReadiness(str, Enum):
    """Explicit readiness state of a repository's searchable vector/code index."""

    READY = "READY"  # sync_status == SYNCED and file_count > 0 and chunk_count > 0
    EMPTY = "EMPTY"  # sync_status == SYNCED and (file_count == 0 or chunk_count == 0)
    PARTIAL = "PARTIAL"  # chunk_count > 0 and (sync_status in (SYNCING, FAILED) or indexed_file_count < file_count)
    NOT_INDEXED = "NOT_INDEXED"  # sync_status == NOT_SYNCED (or SYNCING with chunk_count == 0)
    FAILED = "FAILED"  # sync_status == FAILED and chunk_count == 0


@dataclass(frozen=True)
class IndexReadinessReport:
    """Structured readiness report shared across Repository API and AI consumers."""

    status: IndexReadiness
    is_ready: bool
    has_any_chunks: bool
    file_count: int
    chunk_count: int
    files_with_chunks_count: int | None = None
    reason: str = ""


def _coerce_non_negative_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def compute_index_readiness(
    *,
    sync_status: SyncStatus | str | None,
    file_count: int,
    chunk_count: int,
    files_with_chunks_count: int | None = None,
    last_sync_error: str | None = None,
) -> IndexReadinessReport:
    """Derive the canonical IndexReadinessReport from repository sync state and chunk counts."""
    normalized_files = _coerce_non_negative_int(file_count)
    normalized_chunks = _coerce_non_negative_int(chunk_count)
    normalized_files_with_chunks = (
        _coerce_non_negative_int(files_with_chunks_count)
        if files_with_chunks_count is not None
        else None
    )

    raw_status = getattr(sync_status, "value", sync_status)
    status_str = str(raw_status or "NOT_SYNCED").strip().upper()
    if "." in status_str:
        # Handle stringified enum names like "SyncStatus.SYNCED" defensively
        status_str = status_str.split(".")[-1]

    cleaned_error = last_sync_error.strip() if isinstance(last_sync_error, str) and last_sync_error.strip() else None

    readiness: IndexReadiness
    reason: str

    if status_str == "FAILED":
        if normalized_chunks > 0:
            readiness = IndexReadiness.PARTIAL
            reason = "Last sync failed, but partial indexed chunks exist."
        else:
            readiness = IndexReadiness.FAILED
            reason = cleaned_error or "Repository synchronization failed with no indexed code chunks."
    elif status_str == "NOT_SYNCED":
        if normalized_chunks > 0:
            readiness = IndexReadiness.PARTIAL
            reason = "Repository has stale or partial indexed chunks pending synchronization."
        else:
            readiness = IndexReadiness.NOT_INDEXED
            reason = "Repository has not been indexed yet."
    elif status_str == "SYNCING":
        if normalized_chunks > 0:
            readiness = IndexReadiness.PARTIAL
            reason = "Repository re-sync in progress; serving existing indexed chunks."
        else:
            readiness = IndexReadiness.NOT_INDEXED
            reason = "Initial repository indexing is in progress."
    elif status_str == "SYNCED":
        if normalized_files == 0 or normalized_chunks == 0:
            readiness = IndexReadiness.EMPTY
            if normalized_files > 0:
                reason = "Repository has 0 persisted code chunks and requires re-indexing."
            else:
                reason = "Repository contains no indexable source files."
        elif normalized_files_with_chunks is not None and normalized_files_with_chunks < normalized_files:
            readiness = IndexReadiness.PARTIAL
            reason = f"{normalized_files_with_chunks}/{normalized_files} files have persisted chunks."
        else:
            readiness = IndexReadiness.READY
            reason = "Repository index is ready for AI retrieval."
    else:
        readiness = IndexReadiness.NOT_INDEXED
        reason = "Repository has not been indexed yet."

    return IndexReadinessReport(
        status=readiness,
        is_ready=(readiness == IndexReadiness.READY),
        has_any_chunks=(normalized_chunks > 0),
        file_count=normalized_files,
        chunk_count=normalized_chunks,
        files_with_chunks_count=normalized_files_with_chunks,
        reason=reason,
    )


def _fetch_repository_sync(db: Session | Any, repository_id: UUID) -> Repository | None:
    if hasattr(db, "get"):
        repo = db.get(Repository, repository_id)
        if repo is not None:
            return repo
    if hasattr(db, "execute"):
        res = db.execute(select(Repository).where(Repository.id == repository_id))
        if hasattr(res, "scalar_one_or_none"):
            return res.scalar_one_or_none()
    return None


def _is_usable_sync_db(db: Any) -> bool:
    if db is None or getattr(db, "_is_mock_db", False) is True:
        return False
    return hasattr(db, "execute") and not inspect.iscoroutinefunction(db.execute)


def get_repository_index_readiness(
    db: Session | Any,
    repository: Repository | UUID,
    *,
    use_live_counts: bool = False,
) -> IndexReadinessReport:
    """Compute IndexReadinessReport synchronously from a Repository instance or ID."""
    repo_obj: Repository | None
    repo_id: UUID | None = None

    if isinstance(repository, UUID):
        repo_id = repository
        repo_obj = _fetch_repository_sync(db, repository) if _is_usable_sync_db(db) else None
    elif isinstance(repository, str):
        try:
            repo_id = UUID(repository)
        except ValueError:
            repo_id = None
        repo_obj = (
            _fetch_repository_sync(db, repo_id)
            if (repo_id is not None and _is_usable_sync_db(db))
            else None
        )
    else:
        repo_obj = repository
        raw_id = getattr(repository, "id", None)
        if isinstance(raw_id, UUID):
            repo_id = raw_id
        elif isinstance(raw_id, str):
            try:
                repo_id = UUID(raw_id)
            except ValueError:
                repo_id = None

    if repo_obj is None:
        return IndexReadinessReport(
            status=IndexReadiness.NOT_INDEXED,
            is_ready=False,
            has_any_chunks=False,
            file_count=0,
            chunk_count=0,
            files_with_chunks_count=None,
            reason="Repository not found.",
        )

    file_count = _coerce_non_negative_int(getattr(repo_obj, "file_count", 0))
    chunk_count = _coerce_non_negative_int(getattr(repo_obj, "chunk_count", 0))
    files_with_chunks_count: int | None = None

    if use_live_counts and repo_id is not None and _is_usable_sync_db(db):
        live_files = db.execute(
            select(func.count(RepositoryFile.id)).where(RepositoryFile.repository_id == repo_id)
        ).scalar()
        if isinstance(live_files, int) and not isinstance(live_files, bool):
            file_count = max(0, live_files)

        chunk_row = db.execute(
            select(
                func.count(CodeChunk.id),
                func.count(func.distinct(CodeChunk.file_id)),
            ).where(CodeChunk.repository_id == repo_id)
        ).first()
        if chunk_row is not None:
            raw_chunks, raw_distinct_files = chunk_row[0], chunk_row[1]
            if isinstance(raw_chunks, int) and not isinstance(raw_chunks, bool):
                chunk_count = max(0, raw_chunks)
            if isinstance(raw_distinct_files, int) and not isinstance(raw_distinct_files, bool):
                files_with_chunks_count = max(0, raw_distinct_files)

    return compute_index_readiness(
        sync_status=getattr(repo_obj, "sync_status", None),
        file_count=file_count,
        chunk_count=chunk_count,
        files_with_chunks_count=files_with_chunks_count,
        last_sync_error=getattr(repo_obj, "last_sync_error", None),
    )


async def _get_repository_index_readiness_from_async_session(
    session: Any,
    repository_id: UUID,
) -> IndexReadinessReport:
    repo_res = await session.execute(select(Repository).where(Repository.id == repository_id))
    repo_obj = repo_res.scalar_one_or_none() if hasattr(repo_res, "scalar_one_or_none") else None
    if repo_obj is None:
        return IndexReadinessReport(
            status=IndexReadiness.NOT_INDEXED,
            is_ready=False,
            has_any_chunks=False,
            file_count=0,
            chunk_count=0,
            files_with_chunks_count=None,
            reason="Repository not found.",
        )

    file_res = await session.execute(
        select(func.count(RepositoryFile.id)).where(RepositoryFile.repository_id == repository_id)
    )
    live_files = file_res.scalar() if hasattr(file_res, "scalar") else None
    file_count = (
        max(0, live_files)
        if isinstance(live_files, int) and not isinstance(live_files, bool)
        else _coerce_non_negative_int(getattr(repo_obj, "file_count", 0))
    )

    chunk_res = await session.execute(
        select(
            func.count(CodeChunk.id),
            func.count(func.distinct(CodeChunk.file_id)),
        ).where(CodeChunk.repository_id == repository_id)
    )
    chunk_row = chunk_res.first() if hasattr(chunk_res, "first") else None
    chunk_count = _coerce_non_negative_int(getattr(repo_obj, "chunk_count", 0))
    files_with_chunks_count: int | None = None
    if chunk_row is not None:
        raw_chunks, raw_distinct_files = chunk_row[0], chunk_row[1]
        if isinstance(raw_chunks, int) and not isinstance(raw_chunks, bool):
            chunk_count = max(0, raw_chunks)
        if isinstance(raw_distinct_files, int) and not isinstance(raw_distinct_files, bool):
            files_with_chunks_count = max(0, raw_distinct_files)

    return compute_index_readiness(
        sync_status=getattr(repo_obj, "sync_status", None),
        file_count=file_count,
        chunk_count=chunk_count,
        files_with_chunks_count=files_with_chunks_count,
        last_sync_error=getattr(repo_obj, "last_sync_error", None),
    )


async def get_repository_index_readiness_async(
    db: Any,
    repository_id: UUID,
) -> IndexReadinessReport:
    """Compute live IndexReadinessReport asynchronously from AsyncSession, sync Session, or sessionmaker."""
    if db is None or getattr(db, "_is_mock_db", False) is True:
        return IndexReadinessReport(
            status=IndexReadiness.NOT_INDEXED,
            is_ready=False,
            has_any_chunks=False,
            file_count=0,
            chunk_count=0,
            files_with_chunks_count=None,
            reason="Repository not found.",
        )

    if hasattr(db, "execute"):
        if inspect.iscoroutinefunction(db.execute):
            return await _get_repository_index_readiness_from_async_session(db, repository_id)
        return await run_db(
            db,
            get_repository_index_readiness,
            db,
            repository_id,
            use_live_counts=True,
        )

    if callable(db):
        ctx = db()
        if hasattr(ctx, "__aenter__"):
            async with ctx as session:
                return await _get_repository_index_readiness_from_async_session(session, repository_id)
        if hasattr(ctx, "__enter__"):
            with ctx as session:
                return await run_db(
                    session,
                    get_repository_index_readiness,
                    session,
                    repository_id,
                    use_live_counts=True,
                )

    return IndexReadinessReport(
        status=IndexReadiness.NOT_INDEXED,
        is_ready=False,
        has_any_chunks=False,
        file_count=0,
        chunk_count=0,
        files_with_chunks_count=None,
        reason="Repository not found.",
    )
