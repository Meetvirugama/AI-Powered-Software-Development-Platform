"""Authoritative PostgreSQL repository index-state checks and read tokens."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from unittest.mock import Mock
from uuid import UUID

from sqlalchemy import select

from .base import RepositoryIndexUnavailableError

logger = logging.getLogger(__name__)

StateReaderFn = Callable[[UUID], Any]

__all__ = [
    "RepositoryIndexState",
    "StateReaderFn",
    "index_unavailable_to_api_error",
    "is_usable_db_handle",
    "load_repository_index_state",
    "make_db_state_reader",
    "normalize_sync_status",
    "require_ready",
    "require_same_ready_state",
    "tag_chunks_with_index_state",
    "verify_chunks_index_state",
]


def normalize_sync_status(raw_status: Any) -> str | None:
    """Normalize enum or string sync status into upper-case canonical text."""
    if raw_status is None:
        return None
    val = getattr(raw_status, "value", raw_status)
    text = str(val or "").strip().upper()
    if "." in text:
        text = text.split(".")[-1]
    return text or None


def _clean_optional_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def is_usable_db_handle(db_factory: Any) -> bool:
    """Return True when ``db_factory`` is a real session or session factory (not None/Mock)."""
    if db_factory is None:
        return False
    if isinstance(db_factory, Mock) or getattr(db_factory, "_is_mock_db", False) is True:
        return False
    return hasattr(db_factory, "execute") or callable(db_factory)


@dataclass(frozen=True)
class RepositoryIndexState:
    """Authoritative point-in-time index readiness snapshot for one repository."""

    repository_id: UUID
    sync_status: str | None
    active_index_generation: str | None
    last_indexed_commit_sha: str | None = None
    active_commit_sha: str | None = None
    last_sync_error: str | None = None
    file_count: int = 0
    chunk_count: int = 0

    def __post_init__(self) -> None:
        repo_uuid = (
            self.repository_id
            if isinstance(self.repository_id, UUID)
            else UUID(str(self.repository_id))
        )
        object.__setattr__(self, "repository_id", repo_uuid)
        object.__setattr__(self, "sync_status", normalize_sync_status(self.sync_status))
        object.__setattr__(self, "active_index_generation", _clean_optional_str(self.active_index_generation))
        object.__setattr__(self, "last_indexed_commit_sha", _clean_optional_str(self.last_indexed_commit_sha))
        object.__setattr__(self, "active_commit_sha", _clean_optional_str(self.active_commit_sha))
        object.__setattr__(self, "last_sync_error", _clean_optional_str(self.last_sync_error))

    @property
    def source_revision(self) -> str | None:
        """Return immutable indexed commit SHA if known (never a mutable branch name)."""
        return self.last_indexed_commit_sha or self.active_commit_sha

    @property
    def is_ready(self) -> bool:
        """Serve only when sync_status == SYNCED and nonempty generation exists."""
        return (
            self.sync_status == "SYNCED"
            and isinstance(self.active_index_generation, str)
            and bool(self.active_index_generation)
        )

    @property
    def read_token(self) -> tuple[str, str, str | None]:
        """Immutable consistency token capturing repo, active generation, and indexed SHA."""
        return (
            str(self.repository_id),
            self.active_index_generation or "",
            self.source_revision,
        )


def _row_to_index_state(repo_uuid: UUID, row: Any) -> RepositoryIndexState:
    return RepositoryIndexState(
        repository_id=repo_uuid,
        sync_status=row[0],
        active_index_generation=row[1],
        last_indexed_commit_sha=row[2],
        active_commit_sha=row[3],
        last_sync_error=row[4],
        file_count=int(row[5] or 0) if len(row) > 5 and row[5] is not None else 0,
        chunk_count=int(row[6] or 0) if len(row) > 6 and row[6] is not None else 0,
    )


async def _query_state_in_session(session: Any, repo_uuid: UUID) -> RepositoryIndexState:
    from app.models.repository import Repository as DBRepo

    stmt = (
        select(
            DBRepo.sync_status,
            DBRepo.active_index_generation,
            DBRepo.last_indexed_commit_sha,
            DBRepo.active_commit_sha,
            DBRepo.last_sync_error,
            DBRepo.file_count,
            DBRepo.chunk_count,
        )
        .where(DBRepo.id == repo_uuid)
        .execution_options(populate_existing=True)
    )
    exec_fn = session.execute
    if inspect.iscoroutinefunction(exec_fn):
        res = await session.execute(stmt)
    else:
        res = session.execute(stmt)
    row = res.first()
    if row is None:
        raise RepositoryIndexUnavailableError(
            f"Repository {repo_uuid} was not found.",
            reason="index_not_ready",
            repo_id=str(repo_uuid),
            sync_status=None,
        )
    return _row_to_index_state(repo_uuid, row)


async def load_repository_index_state(
    db_factory: Any,
    repository_id: UUID | str,
    *,
    reader: StateReaderFn | None = None,
) -> RepositoryIndexState:
    """Load fresh repository index state from the authoritative DB or injected reader.

    Never fabricates a ready state when the DB is unavailable or errors occur.
    """
    repo_uuid = repository_id if isinstance(repository_id, UUID) else UUID(str(repository_id))

    if reader is not None:
        try:
            loaded = reader(repo_uuid)
            if inspect.isawaitable(loaded):
                loaded = await loaded
        except RepositoryIndexUnavailableError:
            raise
        except Exception as exc:
            logger.warning(
                "repository_index_state_reader_failed",
                extra={"repo_id": str(repo_uuid), "error": str(exc)},
            )
            raise RepositoryIndexUnavailableError(
                "Repository index readiness could not be verified. Please retry shortly.",
                reason="state_unavailable",
                repo_id=str(repo_uuid),
            ) from exc

        if not isinstance(loaded, RepositoryIndexState):
            raise RepositoryIndexUnavailableError(
                "Repository index readiness reader returned no state.",
                reason="state_unavailable",
                repo_id=str(repo_uuid),
            )
        return loaded

    if not is_usable_db_handle(db_factory):
        raise RepositoryIndexUnavailableError(
            "Repository index state database connection is unavailable.",
            reason="state_unavailable",
            repo_id=str(repo_uuid),
        )

    try:
        # Session factory callable (preferred short-lived independent session per check)
        if callable(db_factory) and not hasattr(db_factory, "execute"):
            factory_cls = getattr(db_factory, "class_", None)
            if factory_cls is not None and not hasattr(factory_cls, "__aenter__"):
                def _run_sync() -> RepositoryIndexState:
                    from app.models.repository import Repository as DBRepo

                    with db_factory() as sess:
                        stmt = (
                            select(
                                DBRepo.sync_status,
                                DBRepo.active_index_generation,
                                DBRepo.last_indexed_commit_sha,
                                DBRepo.active_commit_sha,
                                DBRepo.last_sync_error,
                                DBRepo.file_count,
                                DBRepo.chunk_count,
                            )
                            .where(DBRepo.id == repo_uuid)
                            .execution_options(populate_existing=True)
                        )
                        row = sess.execute(stmt).first()
                        if row is None:
                            raise RepositoryIndexUnavailableError(
                                f"Repository {repo_uuid} was not found.",
                                reason="index_not_ready",
                                repo_id=str(repo_uuid),
                                sync_status=None,
                            )
                        return _row_to_index_state(repo_uuid, row)

                return await asyncio.to_thread(_run_sync)

            candidate = db_factory()
            if hasattr(candidate, "__aenter__"):
                async with candidate as sess:
                    return await _query_state_in_session(sess, repo_uuid)
            with candidate as sess:
                return await _query_state_in_session(sess, repo_uuid)

        # Direct session passed in (tests / caller-managed session): expire cache & run scalar query
        if hasattr(db_factory, "expire_all") and callable(db_factory.expire_all):
            try:
                res = db_factory.expire_all()
                if inspect.isawaitable(res):
                    await res
            except Exception:
                pass
        return await _query_state_in_session(db_factory, repo_uuid)
    except RepositoryIndexUnavailableError:
        raise
    except Exception as exc:
        logger.warning(
            "repository_index_state_db_error",
            extra={"repo_id": str(repo_uuid), "error": str(exc)},
        )
        raise RepositoryIndexUnavailableError(
            "Repository index readiness could not be verified from database.",
            reason="state_unavailable",
            repo_id=str(repo_uuid),
        ) from exc


def make_db_state_reader(db_factory: Any) -> StateReaderFn:
    """Create a bound async state-reader callable backed by ``db_factory``."""

    async def _reader(repository_id: UUID) -> RepositoryIndexState:
        return await load_repository_index_state(db_factory, repository_id)

    return _reader


def require_ready(
    state: RepositoryIndexState | None,
    repository_id: UUID | str | None = None,
) -> RepositoryIndexState:
    """Ensure ``state`` represents a ready, committed generation."""
    if state is None:
        raise RepositoryIndexUnavailableError(
            "Repository index state is unavailable.",
            reason="state_unavailable",
            repo_id=str(repository_id) if repository_id is not None else None,
        )

    if repository_id is not None:
        expected_uuid = repository_id if isinstance(repository_id, UUID) else UUID(str(repository_id))
        if state.repository_id != expected_uuid:
            raise RepositoryIndexUnavailableError(
                "Repository index state belongs to a different repository.",
                reason="index_not_ready",
                repo_id=str(expected_uuid),
                sync_status=state.sync_status,
                actual_generation=state.active_index_generation,
            )

    if not state.is_ready:
        status_label = state.sync_status or "UNKNOWN"
        raise RepositoryIndexUnavailableError(
            f"Repository index is not ready (status={status_label}). Please retry once synchronization completes.",
            reason="index_not_ready",
            repo_id=str(state.repository_id),
            sync_status=state.sync_status,
            actual_generation=state.active_index_generation,
        )

    return state


def require_same_ready_state(
    expected: RepositoryIndexState,
    actual: RepositoryIndexState | None,
) -> RepositoryIndexState:
    """Ensure ``actual`` is ready and matches ``expected`` generation and commit SHA."""
    require_ready(expected, expected.repository_id)
    verified = require_ready(actual, expected.repository_id)

    if verified.read_token != expected.read_token:
        raise RepositoryIndexUnavailableError(
            "Repository index changed while processing the request. Please retry.",
            reason="index_changed",
            repo_id=str(expected.repository_id),
            sync_status=verified.sync_status,
            expected_generation=expected.active_index_generation,
            actual_generation=verified.active_index_generation,
        )

    return verified


def tag_chunks_with_index_state(
    chunks: Iterable[Any],
    state: RepositoryIndexState,
) -> list[Any]:
    """Attach authoritative generation and source revision metadata to returned chunks."""
    out: list[Any] = []
    for chunk in chunks:
        meta = dict(getattr(chunk, "metadata", None) or {})
        meta["index_generation"] = state.active_index_generation
        if state.source_revision is not None:
            meta["source_revision"] = state.source_revision
        try:
            chunk.metadata = meta
        except Exception:
            pass
        out.append(chunk)
    return out


def verify_chunks_index_state(
    chunks: Iterable[Any],
    expected: RepositoryIndexState,
    *,
    require_generation_tag: bool = False,
) -> bool:
    """Return True only if all chunks belong to ``expected`` repository, generation, and SHA."""
    expected_repo_str = str(expected.repository_id)
    for chunk in chunks:
        chunk_repo = getattr(chunk, "repository_id", None)
        if chunk_repo is not None and str(chunk_repo) != expected_repo_str:
            return False

        meta = getattr(chunk, "metadata", None)
        if not isinstance(meta, Mapping):
            if require_generation_tag:
                return False
            continue

        chunk_gen = _clean_optional_str(meta.get("index_generation"))
        if require_generation_tag and not chunk_gen:
            return False
        if chunk_gen is not None and chunk_gen != expected.active_index_generation:
            return False

        chunk_rev = _clean_optional_str(meta.get("source_revision"))
        if chunk_rev is not None:
            if expected.source_revision is None or chunk_rev != expected.source_revision:
                return False

    return True


def index_unavailable_to_api_error(exc: RepositoryIndexUnavailableError) -> Any:
    """Map typed consistency error to HTTP 503 / retryable APIError."""
    from app.core.errors import APIError, ErrorCode

    if exc.reason == "index_changed":
        message = (
            "The repository index was updated while your request was in progress. "
            "Please retry your question."
        )
    elif exc.reason == "state_unavailable":
        message = (
            "Repository index readiness could not be verified right now. "
            "Please retry shortly."
        )
    else:
        status_hint = (exc.sync_status or "").upper()
        if status_hint == "SYNCING":
            message = "Repository indexing is currently in progress. Please retry once indexing completes."
        elif status_hint == "FAILED":
            message = (
                "The repository index is not ready because the last synchronization failed. "
                "Please re-sync the repository and retry."
            )
        else:
            message = "Repository index is not ready yet. Please sync the repository and retry shortly."

    return APIError(
        503,
        ErrorCode.SERVICE_UNAVAILABLE,
        message,
        retryable=True,
    )
