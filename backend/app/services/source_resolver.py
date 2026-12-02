"""Shared, authorization-enforcing source resolution service (SYNC-012, SYNC-018).

Provides a single canonical entry point (``SourceResolver.read``) for all repository
source consumers (Explorer, Agent Chat tools, Normal Chat, Bug Hunter, Explain,
Test Studio, and Code Review):

1. Enforces fail-closed repository ownership (``Repository.id == repository_id AND Repository.user_id == user_id``).
2. Validates relative repository paths via ``require_safe_repo_path``.
3. Resolves exact, repo-prefixed, and unambiguous suffix paths deterministically.
4. Reads indexed ``CodeChunk`` records first (with partial line-range slicing).
5. Falls back to authorized ``GitHubSourceService`` + ``SourceRevisionCache`` when chunks
   are missing or do not cover the requested span.
6. Isolates blocking sync PostgreSQL queries inside short-lived ``SessionLocal()`` instances
   within ``asyncio.to_thread`` so ``asyncio.wait_for`` timeouts never corrupt request sessions.
7. Redacts secrets via ``redact()`` and returns explicit provenance and latency metadata.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from indexer.chunker import reconstruct_file_from_chunks
from sqlalchemy import select

from app.core.errors import APIError
from app.core.input_security import require_safe_repo_path
from app.core.secret_redaction import redact
from app.integrations.github.cache import SourceRevisionCache
from app.integrations.github.schemas import FileContentRequest
from app.integrations.github.source_service import GitHubSourceService
from app.models.code_chunk import CodeChunk as DBCodeChunk
from app.models.repository import Repository
from app.models.repository_file import RepositoryFile as DBRepoFile

logger = logging.getLogger(__name__)

# Optional override hook for tests; falls back to app.core.database.SessionLocal when None.
SessionLocal: Any = None

SourceProvenance = Literal["db_chunk", "github_fallback", "none"]
SourceResolutionStatus = Literal[
    "ok",
    "file_not_found",
    "ambiguous_path",
    "line_range_out_of_bounds",
    "binary_file",
    "github_auth_failed",
    "github_fallback_unavailable",
    "github_retrieval_failed",
    "unauthorized",
    "invalid_path",
    "invalid_range",
    "timeout",
    "retrieval_error",
]


@dataclass
class SourceResolutionResult:
    """Structured result returned by ``SourceResolver.read``."""

    ok: bool
    repository_id: UUID
    file_path: str
    content: str | None = None
    start_line: int = 1
    end_line: int = 1
    total_file_lines: int = 0
    provenance: SourceProvenance = "none"
    status: SourceResolutionStatus = "ok"
    error_message: str | None = None
    file_id: UUID | None = None
    language: str | None = None
    commit_sha: str | None = None
    ref: str | None = None
    is_binary: bool = False
    from_cache: bool = False
    ambiguity_candidates: list[str] = field(default_factory=list)
    latency_ms: float = 0.0


@dataclass
class PathResolutionInfo:
    """Resolved repository and file metadata from deterministic path lookup."""

    file_record: Any = None
    repo_record: Any = None
    resolved_path: str | None = None
    ambiguity_candidates: list[str] = field(default_factory=list)

    @property
    def is_ambiguous(self) -> bool:
        return len(self.ambiguity_candidates) > 1


def _get_session_local() -> Any:
    if SessionLocal is not None:
        return SessionLocal
    from app.core.database import SessionLocal as _DefaultSessionLocal

    return _DefaultSessionLocal


def _should_use_caller_session(db: Any) -> bool:
    from ai.agent.db import should_use_inline_session

    return should_use_inline_session(db)


def _session_factory_for_db(db: Any) -> Any:
    from ai.agent.db import resolve_sync_session_factory

    return resolve_sync_session_factory(db, override_factory=SessionLocal)


def _is_mock_or_sqlite_session(db: Any) -> bool:
    from ai.agent.db import _is_mock_or_sqlite_session as _shared_is_mock_or_sqlite

    return _shared_is_mock_or_sqlite(db)


def _extract_query_results(res: Any, *, scalar_one: bool) -> Any:
    scalars = getattr(res, "scalars", None)
    if callable(scalars):
        return scalars().first() if scalar_one else list(scalars().all())
    if scalar_one:
        return getattr(res, "scalar_one_or_none", lambda: None)()
    return list(getattr(res, "all", list)())


def _execute_in_isolated_sync_session(session_factory: Any, stmt: Any, *, scalar_one: bool) -> Any:
    with session_factory() as isolated_db:
        res = isolated_db.execute(stmt)
        out = _extract_query_results(res, scalar_one=scalar_one)
        expunge_all = getattr(isolated_db, "expunge_all", None)
        if callable(expunge_all):
            try:
                expunge_all()
            except Exception as exc:  # noqa: BLE001
                logger.debug("isolated_session_expunge_skipped", extra={"error": str(exc)})
        return out


async def _run_isolated_db_query(db: Any, stmt: Any, *, scalar_one: bool = False) -> Any:
    """Execute a SQLAlchemy query safely across AsyncSession, sessionmaker, SQLite, or Postgres Session."""
    if db is None:
        return None if scalar_one else []

    if callable(db) and not hasattr(db, "execute"):
        session_factory = db
        candidate = session_factory()
        if hasattr(candidate, "__aenter__"):
            async with candidate as s:
                res = await s.execute(stmt)
                return _extract_query_results(res, scalar_one=scalar_one)
        is_local = _should_use_caller_session(candidate)
        if hasattr(candidate, "__exit__"):
            candidate.__exit__(None, None, None)
        elif hasattr(candidate, "close"):
            candidate.close()
        if is_local:
            with session_factory() as s:
                res = s.execute(stmt)
                return _extract_query_results(res, scalar_one=scalar_one)
        return await asyncio.to_thread(
            _execute_in_isolated_sync_session,
            session_factory,
            stmt,
            scalar_one=scalar_one,
        )

    if hasattr(db, "execute"):
        execute_fn = db.execute
        if inspect.iscoroutinefunction(execute_fn):
            res = await db.execute(stmt)
            return _extract_query_results(res, scalar_one=scalar_one)

        if _should_use_caller_session(db):
            res = db.execute(stmt)
            return _extract_query_results(res, scalar_one=scalar_one)

        # SYNC-018: Use an isolated short-lived SessionLocal() inside to_thread for Postgres
        # so asyncio.wait_for cancellations never leave a thread mutating the request Session.
        session_factory = _session_factory_for_db(db)
        return await asyncio.to_thread(
            _execute_in_isolated_sync_session,
            session_factory,
            stmt,
            scalar_one=scalar_one,
        )

    return None if scalar_one else []


def _normalize_rel(path: str) -> str:
    return path.replace("\\", "/").strip().lstrip("/")


def _chunks_cover_span(
    chunks: list[Any],
    start_line: int,
    end_line: int | None,
    *,
    total_lines: int | None = None,
) -> bool:
    """Return True if chunks contiguously cover `[start_line..end_line]` (allowing <=2 blank lines between chunks)."""
    intervals: list[tuple[int, int]] = []
    for c in chunks:
        s_ln = getattr(c, "start_line", None)
        e_ln = getattr(c, "end_line", None)
        if isinstance(s_ln, int) and isinstance(e_ln, int) and s_ln > 0 and e_ln >= s_ln:
            intervals.append((s_ln, e_ln))
    if not intervals:
        return False

    intervals.sort(key=lambda pair: (pair[0], pair[1]))
    merged: list[list[int]] = []
    for s_ln, e_ln in intervals:
        if not merged or s_ln > merged[-1][1] + 1:
            merged.append([s_ln, e_ln])
        elif e_ln > merged[-1][1]:
            merged[-1][1] = e_ln

    req_start = max(1, start_line)
    target_end: int | None = end_line
    if target_end is None:
        if isinstance(total_lines, int) and total_lines > 0:
            target_end = total_lines
        else:
            return any(e_ln >= req_start for _, e_ln in merged)
    elif isinstance(total_lines, int) and total_lines > 0:
        target_end = min(target_end, total_lines)

    if target_end < req_start:
        return any(s_ln <= req_start <= e_ln for s_ln, e_ln in merged)

    overlapping = [(s_ln, e_ln) for s_ln, e_ln in merged if e_ln >= req_start and s_ln <= target_end]
    if not overlapping:
        return False

    # Allow at most 1 uncovered leading/trailing blank line (SymbolChunker strips pure-whitespace edges)
    if overlapping[0][0] > req_start + 1:
        return False
    if overlapping[-1][1] < target_end - 1:
        return False

    # Allow <= 2 blank lines between adjacent AST symbol chunks (e.g., PEP-8 spacing)
    for (_, prev_end), (next_start, _) in zip(overlapping, overlapping[1:]):
        if next_start - prev_end - 1 > 2:
            return False
    return True


def _build_github_candidates(
    clean_path: str,
    repo_record: Any,
    resolved_db_path: str | None = None,
) -> list[str]:
    """Build ordered, deduplicated GitHub Contents API path candidates.

    Avoids redundant calls that ``GitHubSourceService.get_file_content`` already handles
    internally (stripping ``{repo_name}/`` on 404).
    """
    raw_candidates: list[str] = []
    if resolved_db_path:
        raw_candidates.append(_normalize_rel(resolved_db_path))
    norm_clean = _normalize_rel(clean_path)
    if norm_clean and norm_clean not in raw_candidates:
        raw_candidates.append(norm_clean)

    repo_name = (getattr(repo_record, "name", None) or "").strip()
    if repo_name and norm_clean.startswith(f"{repo_name}/"):
        stripped = norm_clean[len(repo_name) + 1 :]
        if stripped and stripped not in raw_candidates:
            raw_candidates.append(stripped)
    elif resolved_db_path and repo_name:
        norm_resolved = _normalize_rel(resolved_db_path)
        if norm_resolved.startswith(f"{repo_name}/"):
            stripped_db = norm_resolved[len(repo_name) + 1 :]
            if stripped_db and stripped_db not in raw_candidates:
                raw_candidates.append(stripped_db)

    # Deduplicate paths that get_file_content already tries in a single call
    deduped: list[str] = []
    covered_by_previous: set[str] = set()
    for cand in raw_candidates:
        if not cand or cand in covered_by_previous:
            continue
        deduped.append(cand)
        covered_by_previous.add(cand)
        if repo_name and cand.startswith(f"{repo_name}/"):
            stripped_inner = cand[len(repo_name) + 1 :]
            if stripped_inner:
                covered_by_previous.add(stripped_inner)
    return deduped


class SourceResolver:
    """Canonical DB-first + authorized GitHub fallback source retrieval service."""

    def __init__(
        self,
        db: Any = None,
        *,
        github_source_service: GitHubSourceService | None = None,
        cache: SourceRevisionCache | None = None,
    ) -> None:
        self._db = db
        self._github_source_service = github_source_service
        if cache is not None:
            self._cache = cache
        else:
            try:
                from app.core.redis import get_redis

                self._cache = SourceRevisionCache(redis_client=get_redis())
            except Exception:  # noqa: BLE001
                self._cache = SourceRevisionCache()

    def _get_github_source_service(self) -> GitHubSourceService:
        if self._github_source_service is not None:
            return self._github_source_service
        gh_db = self._db
        if (
            self._db is not None
            and hasattr(self._db, "execute")
            and not inspect.iscoroutinefunction(self._db.execute)
            and not _should_use_caller_session(self._db)
        ):
            # Pass a matching session factory so GitHubSourceService runs DB queries off-thread
            # in isolated short-lived sessions rather than sharing the request Session.
            gh_db = _session_factory_for_db(self._db)
        return GitHubSourceService(gh_db, cache=self._cache)

    async def _load_authorized_repository(
        self,
        repository_id: UUID,
        user_uuid: UUID,
        *,
        preloaded_repo: Any = None,
    ) -> Any:
        if (
            preloaded_repo is not None
            and getattr(preloaded_repo, "id", None) == repository_id
            and getattr(preloaded_repo, "user_id", None) == user_uuid
        ):
            return preloaded_repo
        stmt = select(Repository).where(
            Repository.id == repository_id,
            Repository.user_id == user_uuid,
        )
        return await _run_isolated_db_query(self._db, stmt, scalar_one=True)

    async def resolve_path_metadata(
        self,
        repository_id: UUID,
        path: str,
        *,
        user_id: UUID | str | None = None,
        check_ownership: bool = False,
        preloaded_repo: Any = None,
    ) -> PathResolutionInfo:
        """Resolve exact, repository-prefixed, or root-relative paths deterministically."""
        repo_uuid = repository_id if isinstance(repository_id, UUID) else UUID(str(repository_id))
        repo_record = preloaded_repo
        if repo_record is None:
            if check_ownership and user_id is not None:
                user_uuid = user_id if isinstance(user_id, UUID) else UUID(str(user_id))
                repo_stmt = select(Repository).where(
                    Repository.id == repo_uuid,
                    Repository.user_id == user_uuid,
                )
            else:
                repo_stmt = select(Repository).where(Repository.id == repo_uuid)
            repo_record = await _run_isolated_db_query(self._db, repo_stmt, scalar_one=True)

        repo_name = (getattr(repo_record, "name", None) or "").strip()
        norm = _normalize_rel(path)

        # Fast-path exact match avoids loading all repository_files on happy path
        exact_stmt = select(DBRepoFile).where(
            DBRepoFile.repository_id == repo_uuid,
            DBRepoFile.path == norm,
        )
        exact_rec = await _run_isolated_db_query(self._db, exact_stmt, scalar_one=True)
        if exact_rec is not None:
            return PathResolutionInfo(
                file_record=exact_rec,
                repo_record=repo_record,
                resolved_path=exact_rec.path,
            )

        files_stmt = select(DBRepoFile).where(DBRepoFile.repository_id == repo_uuid)
        all_files = await _run_isolated_db_query(self._db, files_stmt, scalar_one=False)
        by_path: dict[str, Any] = {
            _normalize_rel(getattr(f, "path", "")): f
            for f in (all_files or [])
            if getattr(f, "path", None)
        }

        if not by_path:
            return PathResolutionInfo(file_record=None, repo_record=repo_record, resolved_path=norm)

        # 1. Exact normalized match
        if norm in by_path:
            rec = by_path[norm]
            return PathResolutionInfo(file_record=rec, repo_record=repo_record, resolved_path=rec.path)

        # 2. Explicit repository-name prefix normalization
        if repo_name:
            if norm.startswith(f"{repo_name}/"):
                stripped_repo = norm[len(repo_name) + 1 :]
                if stripped_repo in by_path:
                    rec = by_path[stripped_repo]
                    return PathResolutionInfo(file_record=rec, repo_record=repo_record, resolved_path=rec.path)
            else:
                prefixed = f"{repo_name}/{norm}"
                if prefixed in by_path:
                    rec = by_path[prefixed]
                    return PathResolutionInfo(file_record=rec, repo_record=repo_record, resolved_path=rec.path)

        # 3. Root-relative path matching against stored archive/monorepo-prefixed files
        suffix_matches = [rec for p, rec in by_path.items() if p.endswith("/" + norm)]
        if len(suffix_matches) == 1:
            rec = suffix_matches[0]
            return PathResolutionInfo(file_record=rec, repo_record=repo_record, resolved_path=rec.path)
        if len(suffix_matches) > 1:
            return PathResolutionInfo(
                file_record=None,
                repo_record=repo_record,
                resolved_path=None,
                ambiguity_candidates=sorted(rec.path for rec in suffix_matches),
            )

        # 4. Safe single wrapper-prefix strip (only when first segment is NOT a real directory in the repo)
        if "/" in norm:
            first_seg, rest = norm.split("/", 1)
            first_is_real_dir = any(p.startswith(f"{first_seg}/") for p in by_path)
            if not first_is_real_dir and rest:
                if rest in by_path:
                    rec = by_path[rest]
                    return PathResolutionInfo(file_record=rec, repo_record=repo_record, resolved_path=rec.path)
                rest_suffix_matches = [rec for p, rec in by_path.items() if p.endswith("/" + rest)]
                if len(rest_suffix_matches) == 1:
                    rec = rest_suffix_matches[0]
                    return PathResolutionInfo(file_record=rec, repo_record=repo_record, resolved_path=rec.path)
                if len(rest_suffix_matches) > 1:
                    return PathResolutionInfo(
                        file_record=None,
                        repo_record=repo_record,
                        resolved_path=None,
                        ambiguity_candidates=sorted(rec.path for rec in rest_suffix_matches),
                    )

        return PathResolutionInfo(file_record=None, repo_record=repo_record, resolved_path=norm)

    async def list_file_paths(
        self,
        repository_id: UUID,
        *,
        user_id: UUID | str | None,
    ) -> list[str]:
        """Return sorted indexed file paths for an authorized repository."""
        repo_uuid = repository_id if isinstance(repository_id, UUID) else UUID(str(repository_id))
        if not user_id or self._db is None:
            return []
        try:
            user_uuid = user_id if isinstance(user_id, UUID) else UUID(str(user_id))
        except (ValueError, TypeError):
            return []
        repo = await self._load_authorized_repository(repo_uuid, user_uuid)
        if repo is None:
            return []
        stmt = select(DBRepoFile.path).where(DBRepoFile.repository_id == repo_uuid)
        rows = await _run_isolated_db_query(self._db, stmt, scalar_one=False)
        return sorted(str(p) for p in (rows or []) if p)

    async def read_by_file_id(
        self,
        repository_id: UUID,
        file_id: UUID,
        *,
        user_id: UUID | str | None,
        start_line: int | None = None,
        end_line: int | None = None,
        ref: str | None = None,
        allow_github_fallback: bool = True,
        timeout_seconds: float | None = None,
    ) -> SourceResolutionResult:
        """Resolve source content by ``RepositoryFile.id`` with full ownership enforcement."""
        t0 = time.perf_counter()
        repo_uuid = repository_id if isinstance(repository_id, UUID) else UUID(str(repository_id))
        file_uuid = file_id if isinstance(file_id, UUID) else UUID(str(file_id))

        if not user_id:
            return SourceResolutionResult(
                ok=False,
                repository_id=repo_uuid,
                file_path="",
                file_id=file_uuid,
                provenance="none",
                status="unauthorized",
                error_message="Authenticated user ID is required to access repository source.",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
        try:
            user_uuid = user_id if isinstance(user_id, UUID) else UUID(str(user_id))
        except (ValueError, TypeError):
            return SourceResolutionResult(
                ok=False,
                repository_id=repo_uuid,
                file_path="",
                file_id=file_uuid,
                provenance="none",
                status="unauthorized",
                error_message="Invalid authenticated user identifier.",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        if self._db is None:
            return SourceResolutionResult(
                ok=False,
                repository_id=repo_uuid,
                file_path="",
                file_id=file_uuid,
                provenance="none",
                status="retrieval_error",
                error_message="Database session unavailable; cannot verify repository access.",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        repo_record = await self._load_authorized_repository(repo_uuid, user_uuid)
        if repo_record is None:
            return SourceResolutionResult(
                ok=False,
                repository_id=repo_uuid,
                file_path="",
                file_id=file_uuid,
                provenance="none",
                status="unauthorized",
                error_message="Repository does not exist or you do not have access.",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        file_stmt = select(DBRepoFile).where(
            DBRepoFile.id == file_uuid,
            DBRepoFile.repository_id == repo_uuid,
        )
        file_record = await _run_isolated_db_query(self._db, file_stmt, scalar_one=True)
        if file_record is None:
            return SourceResolutionResult(
                ok=False,
                repository_id=repo_uuid,
                file_path="",
                file_id=file_uuid,
                provenance="none",
                status="file_not_found",
                error_message="File not found.",
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        return await self.read(
            repo_uuid,
            file_record.path,
            user_id=user_uuid,
            start_line=start_line,
            end_line=end_line,
            ref=ref,
            allow_github_fallback=allow_github_fallback,
            timeout_seconds=timeout_seconds,
            preloaded_repo=repo_record,
            preloaded_file=file_record,
        )

    async def read(
        self,
        repository_id: UUID,
        path: str,
        *,
        user_id: UUID | str | None,
        start_line: int | None = None,
        end_line: int | None = None,
        ref: str | None = None,
        allow_github_fallback: bool = True,
        timeout_seconds: float | None = None,
        skip_db_chunks: bool = False,
        preloaded_repo: Any = None,
        preloaded_file: Any = None,
        require_pinned_sha: bool = False,
    ) -> SourceResolutionResult:
        """Read repository source (DB-first with authorized GitHub fallback)."""
        t0 = time.perf_counter()
        repo_uuid = repository_id if isinstance(repository_id, UUID) else UUID(str(repository_id))

        async def _execute() -> SourceResolutionResult:
            return await self._read_impl(
                repo_uuid,
                path,
                user_id=user_id,
                start_line=start_line,
                end_line=end_line,
                ref=ref,
                allow_github_fallback=allow_github_fallback,
                skip_db_chunks=skip_db_chunks,
                preloaded_repo=preloaded_repo,
                preloaded_file=preloaded_file,
                require_pinned_sha=require_pinned_sha,
                started_at=t0,
            )

        if timeout_seconds is not None and timeout_seconds > 0:
            try:
                result = await asyncio.wait_for(_execute(), timeout=timeout_seconds)
            except TimeoutError:
                latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                safe_display = str(path or "").strip()
                logger.warning(
                    "source_resolution_timeout",
                    extra={
                        "repository_id": str(repo_uuid),
                        "file_path": safe_display,
                        "timeout_seconds": timeout_seconds,
                        "latency_ms": latency_ms,
                    },
                )
                return SourceResolutionResult(
                    ok=False,
                    repository_id=repo_uuid,
                    file_path=safe_display,
                    provenance="none",
                    status="timeout",
                    error_message=f"Source resolution for '{safe_display}' exceeded {timeout_seconds}s deadline.",
                    latency_ms=latency_ms,
                )
        else:
            result = await _execute()

        result.latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        log_payload = {
            "repository_id": str(repo_uuid),
            "file_path": result.file_path,
            "provenance": result.provenance,
            "status": result.status,
            "ok": result.ok,
            "from_cache": result.from_cache,
            "latency_ms": result.latency_ms,
        }
        if result.ok:
            logger.debug("source_resolution_completed", extra=log_payload)
        else:
            logger.warning("source_resolution_failed", extra={**log_payload, "error": result.error_message})
        return result

    async def _read_impl(
        self,
        repo_uuid: UUID,
        path: str,
        *,
        user_id: UUID | str | None,
        start_line: int | None,
        end_line: int | None,
        ref: str | None,
        allow_github_fallback: bool,
        skip_db_chunks: bool,
        preloaded_repo: Any,
        preloaded_file: Any,
        started_at: float,
        require_pinned_sha: bool = False,
    ) -> SourceResolutionResult:
        def _elapsed() -> float:
            return round((time.perf_counter() - started_at) * 1000.0, 2)

        # 1. Fail-closed user validation
        if not user_id:
            return SourceResolutionResult(
                ok=False,
                repository_id=repo_uuid,
                file_path=str(path or ""),
                provenance="none",
                status="unauthorized",
                error_message="Authenticated user ID is required to access repository source.",
                latency_ms=_elapsed(),
            )
        try:
            user_uuid = user_id if isinstance(user_id, UUID) else UUID(str(user_id))
        except (ValueError, TypeError):
            return SourceResolutionResult(
                ok=False,
                repository_id=repo_uuid,
                file_path=str(path or ""),
                provenance="none",
                status="unauthorized",
                error_message="Invalid authenticated user identifier.",
                latency_ms=_elapsed(),
            )

        # 2. Path safety check
        try:
            safe_path = require_safe_repo_path(path)
        except APIError as exc:
            return SourceResolutionResult(
                ok=False,
                repository_id=repo_uuid,
                file_path=str(path or ""),
                provenance="none",
                status="invalid_path",
                error_message=exc.message,
                latency_ms=_elapsed(),
            )

        # 3. Line-range validation
        if start_line is not None and (isinstance(start_line, bool) or not isinstance(start_line, int) or start_line < 1):
            return SourceResolutionResult(
                ok=False,
                repository_id=repo_uuid,
                file_path=safe_path,
                provenance="none",
                status="invalid_range",
                error_message="start_line must be an integer >= 1.",
                latency_ms=_elapsed(),
            )
        if end_line is not None and (isinstance(end_line, bool) or not isinstance(end_line, int) or end_line < 1):
            return SourceResolutionResult(
                ok=False,
                repository_id=repo_uuid,
                file_path=safe_path,
                provenance="none",
                status="invalid_range",
                error_message="end_line must be an integer >= 1.",
                latency_ms=_elapsed(),
            )
        if start_line is not None and end_line is not None and end_line < start_line:
            return SourceResolutionResult(
                ok=False,
                repository_id=repo_uuid,
                file_path=safe_path,
                provenance="none",
                status="invalid_range",
                error_message="end_line must be greater than or equal to start_line.",
                latency_ms=_elapsed(),
            )

        # 4. Repository ownership check
        if self._db is None and preloaded_repo is None:
            return SourceResolutionResult(
                ok=False,
                repository_id=repo_uuid,
                file_path=safe_path,
                provenance="none",
                status="retrieval_error",
                error_message="Database session unavailable; cannot verify repository access.",
                latency_ms=_elapsed(),
            )

        try:
            repo_record = await self._load_authorized_repository(
                repo_uuid,
                user_uuid,
                preloaded_repo=preloaded_repo,
            )
        except Exception as exc:  # noqa: BLE001
            return SourceResolutionResult(
                ok=False,
                repository_id=repo_uuid,
                file_path=safe_path,
                provenance="none",
                status="retrieval_error",
                error_message=redact(f"Database error verifying repository access: {exc}"),
                latency_ms=_elapsed(),
            )

        if repo_record is None:
            return SourceResolutionResult(
                ok=False,
                repository_id=repo_uuid,
                file_path=safe_path,
                provenance="none",
                status="unauthorized",
                error_message="Repository does not exist or you do not have access.",
                latency_ms=_elapsed(),
            )

        # 5. Deterministic path resolution
        file_record = preloaded_file if (
            preloaded_file is not None
            and getattr(preloaded_file, "repository_id", repo_uuid) == repo_uuid
        ) else None
        if file_record is None:
            try:
                resolution = await self.resolve_path_metadata(
                    repo_uuid,
                    safe_path,
                    user_id=user_uuid,
                    check_ownership=False,
                    preloaded_repo=repo_record,
                )
            except Exception as exc:  # noqa: BLE001
                return SourceResolutionResult(
                    ok=False,
                    repository_id=repo_uuid,
                    file_path=safe_path,
                    provenance="none",
                    status="retrieval_error",
                    error_message=redact(f"Failed to resolve repository path '{safe_path}': {exc}"),
                    latency_ms=_elapsed(),
                )

            if resolution.is_ambiguous:
                return SourceResolutionResult(
                    ok=False,
                    repository_id=repo_uuid,
                    file_path=safe_path,
                    provenance="none",
                    status="ambiguous_path",
                    ambiguity_candidates=list(resolution.ambiguity_candidates),
                    error_message=(
                        f"File path '{safe_path}' is ambiguous and matches multiple repository files: "
                        + ", ".join(resolution.ambiguity_candidates)
                    ),
                    latency_ms=_elapsed(),
                )
            file_record = resolution.file_record

        repo_commit_sha = getattr(repo_record, "last_indexed_commit_sha", None)
        repo_default_ref = getattr(repo_record, "default_branch", None)

        # 6. DB-first CodeChunk reconstruction
        chunks: list[Any] = []
        if file_record is not None and not skip_db_chunks:
            try:
                stmt_chunks = (
                    select(DBCodeChunk)
                    .where(
                        DBCodeChunk.repository_id == repo_uuid,
                        DBCodeChunk.file_id == file_record.id,
                    )
                    .order_by(DBCodeChunk.start_line)
                )
                chunks = list(await _run_isolated_db_query(self._db, stmt_chunks, scalar_one=False) or [])
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "source_resolver_db_chunk_query_failed",
                    extra={
                        "repository_id": str(repo_uuid),
                        "file_path": getattr(file_record, "path", safe_path),
                        "error": redact(str(exc)),
                    },
                )
                chunks = []

            total_lines = int(getattr(file_record, "line_count", 0) or 0)
            size_bytes = int(getattr(file_record, "size_bytes", 0) or 0)

            if total_lines > 0 and start_line is not None and start_line > total_lines:
                return SourceResolutionResult(
                    ok=False,
                    repository_id=repo_uuid,
                    file_path=file_record.path,
                    file_id=file_record.id,
                    language=getattr(file_record, "language", None),
                    total_file_lines=total_lines,
                    provenance="none",
                    status="line_range_out_of_bounds",
                    error_message=(
                        f"Requested start_line {start_line} exceeds file length ({total_lines} lines) "
                        f"for '{file_record.path}'."
                    ),
                    latency_ms=_elapsed(),
                )

            if not chunks and size_bytes == 0 and total_lines == 0:
                if start_line is not None and start_line > 1:
                    return SourceResolutionResult(
                        ok=False,
                        repository_id=repo_uuid,
                        file_path=file_record.path,
                        file_id=file_record.id,
                        language=getattr(file_record, "language", None),
                        total_file_lines=0,
                        provenance="none",
                        status="line_range_out_of_bounds",
                        error_message=f"File '{file_record.path}' is empty (0 lines); cannot read starting at line {start_line}.",
                        latency_ms=_elapsed(),
                    )
                return SourceResolutionResult(
                    ok=True,
                    repository_id=repo_uuid,
                    file_path=file_record.path,
                    content="",
                    start_line=1,
                    end_line=0,
                    total_file_lines=0,
                    provenance="db_chunk",
                    status="ok",
                    file_id=file_record.id,
                    language=getattr(file_record, "language", None),
                    commit_sha=repo_commit_sha,
                    ref=ref or repo_default_ref,
                    latency_ms=_elapsed(),
                )

            partial_db_fallback: SourceResolutionResult | None = None
            if chunks:
                if start_line is None and end_line is None:
                    full_covered = total_lines <= 0 or _chunks_cover_span(
                        chunks, 1, total_lines, total_lines=total_lines
                    )
                    if full_covered:
                        reconstructed = redact(reconstruct_file_from_chunks(chunks))
                        if reconstructed:
                            actual_total = total_lines if total_lines > 0 else len(reconstructed.splitlines())
                            return SourceResolutionResult(
                                ok=True,
                                repository_id=repo_uuid,
                                file_path=file_record.path,
                                content=reconstructed,
                                start_line=1,
                                end_line=max(1, actual_total),
                                total_file_lines=actual_total,
                                provenance="db_chunk",
                                status="ok",
                                file_id=file_record.id,
                                language=getattr(file_record, "language", None),
                                commit_sha=repo_commit_sha,
                                ref=ref or repo_default_ref,
                                latency_ms=_elapsed(),
                            )
                    else:
                        min_chunk_start = min((getattr(c, "start_line", 1) or 1) for c in chunks)
                        max_chunk_end = max((getattr(c, "end_line", 0) or 0) for c in chunks)
                        contiguous_prefix = max_chunk_end >= min_chunk_start > 0 and _chunks_cover_span(
                            chunks, min_chunk_start, max_chunk_end, total_lines=max_chunk_end
                        )
                        if contiguous_prefix:
                            reconstructed = redact(reconstruct_file_from_chunks(chunks))
                            if reconstructed:
                                rec_lines = len(reconstructed.splitlines())
                                partial_db_fallback = SourceResolutionResult(
                                    ok=True,
                                    repository_id=repo_uuid,
                                    file_path=file_record.path,
                                    content=reconstructed,
                                    start_line=1,
                                    end_line=max(1, rec_lines),
                                    total_file_lines=rec_lines,
                                    provenance="db_chunk",
                                    status="ok",
                                    file_id=file_record.id,
                                    language=getattr(file_record, "language", None),
                                    commit_sha=repo_commit_sha,
                                    ref=ref or repo_default_ref,
                                    latency_ms=_elapsed(),
                                )
                else:
                    req_start = start_line or 1
                    req_end = end_line if end_line is not None else (total_lines if total_lines > 0 else None)
                    target_end = (
                        min(req_end, total_lines)
                        if (req_end is not None and total_lines > 0)
                        else req_end
                    )
                    if _chunks_cover_span(
                        chunks,
                        req_start,
                        target_end,
                        total_lines=total_lines if total_lines > 0 else None,
                    ):
                        reconstructed = redact(
                            reconstruct_file_from_chunks(
                                chunks,
                                start_line=req_start,
                                end_line=req_end,
                            )
                        )
                        if reconstructed or total_lines == 0:
                            actual_total = total_lines if total_lines > 0 else len(reconstructed.splitlines())
                            actual_end = (
                                min(req_end, actual_total)
                                if (req_end is not None and actual_total > 0)
                                else actual_total
                            )
                            return SourceResolutionResult(
                                ok=True,
                                repository_id=repo_uuid,
                                file_path=file_record.path,
                                content=reconstructed,
                                start_line=req_start,
                                end_line=max(req_start, actual_end) if actual_total > 0 else 0,
                                total_file_lines=actual_total,
                                provenance="db_chunk",
                                status="ok",
                                file_id=file_record.id,
                                language=getattr(file_record, "language", None),
                                commit_sha=repo_commit_sha,
                                ref=ref or repo_default_ref,
                                latency_ms=_elapsed(),
                            )

        # 7. Authorized GitHub fallback
        if "partial_db_fallback" not in locals():
            partial_db_fallback = None
        display_path = getattr(file_record, "path", None) or safe_path
        if not allow_github_fallback:
            if file_record is not None:
                return SourceResolutionResult(
                    ok=False,
                    repository_id=repo_uuid,
                    file_path=display_path,
                    file_id=file_record.id,
                    language=getattr(file_record, "language", None),
                    provenance="none",
                    status="github_fallback_unavailable",
                    error_message=(
                        f"Indexed chunks unavailable for '{display_path}' and GitHub fallback is disabled."
                    ),
                    latency_ms=_elapsed(),
                )
            return SourceResolutionResult(
                ok=False,
                repository_id=repo_uuid,
                file_path=display_path,
                provenance="none",
                status="file_not_found",
                error_message=f"File '{display_path}' was not found in repository DB.",
                latency_ms=_elapsed(),
            )

        if self._db is None and self._github_source_service is None:
            return SourceResolutionResult(
                ok=False,
                repository_id=repo_uuid,
                file_path=display_path,
                provenance="none",
                status="github_fallback_unavailable",
                error_message="GitHub source fallback unavailable without database session.",
                latency_ms=_elapsed(),
            )

        if require_pinned_sha:
            resolved_ref = (
                ref
                or getattr(repo_record, "last_indexed_commit_sha", None)
                or getattr(repo_record, "active_commit_sha", None)
            )
            if not resolved_ref:
                return SourceResolutionResult(
                    ok=False,
                    repository_id=repo_uuid,
                    file_path=display_path,
                    file_id=getattr(file_record, "id", None),
                    provenance="none",
                    status="github_fallback_unavailable",
                    error_message=(
                        f"GitHub fallback unavailable for '{display_path}': no immutable indexed commit SHA is known."
                    ),
                    latency_ms=_elapsed(),
                )
        else:
            resolved_ref = (
                ref
                or getattr(repo_record, "last_indexed_commit_sha", None)
                or getattr(repo_record, "active_commit_sha", None)
                or getattr(repo_record, "default_branch", None)
            )
        candidates = _build_github_candidates(
            safe_path,
            repo_record,
            resolved_db_path=getattr(file_record, "path", None) if file_record is not None else None,
        )
        if not candidates:
            candidates = [_normalize_rel(display_path)]

        gh_service = self._get_github_source_service()
        last_api_error: APIError | None = None

        for candidate in candidates:
            try:
                resp = await gh_service.get_file_content(
                    repository_id=repo_uuid,
                    user_id=user_uuid,
                    request=FileContentRequest(path=candidate, ref=resolved_ref),
                )
                if (
                    require_pinned_sha
                    and resolved_ref
                    and getattr(resp, "commit_sha", None)
                    and str(resp.commit_sha).strip() != str(resolved_ref).strip()
                ):
                    return SourceResolutionResult(
                        ok=False,
                        repository_id=repo_uuid,
                        file_path=candidate,
                        file_id=getattr(file_record, "id", None),
                        commit_sha=getattr(resp, "commit_sha", None),
                        ref=getattr(resp, "ref", None),
                        provenance="none",
                        status="github_retrieval_failed",
                        error_message=(
                            f"GitHub fallback revision mismatch for '{candidate}' "
                            f"(expected {resolved_ref}, got {resp.commit_sha})."
                        ),
                        latency_ms=_elapsed(),
                    )
            except APIError as api_exc:
                last_api_error = api_exc
                msg_lower = (api_exc.message or "").lower()
                if api_exc.status_code == 404:
                    if "do not have access" in msg_lower:
                        return SourceResolutionResult(
                            ok=False,
                            repository_id=repo_uuid,
                            file_path=candidate,
                            file_id=getattr(file_record, "id", None),
                            provenance="none",
                            status="unauthorized",
                            error_message=api_exc.message,
                            latency_ms=_elapsed(),
                        )
                    if "installation not found" in msg_lower:
                        return SourceResolutionResult(
                            ok=False,
                            repository_id=repo_uuid,
                            file_path=candidate,
                            file_id=getattr(file_record, "id", None),
                            provenance="none",
                            status="github_auth_failed",
                            error_message=api_exc.message,
                            latency_ms=_elapsed(),
                        )
                    continue

                if api_exc.status_code == 400 and "not a file" in (api_exc.message or "").lower():
                    return SourceResolutionResult(
                        ok=False,
                        repository_id=repo_uuid,
                        file_path=candidate,
                        file_id=getattr(file_record, "id", None),
                        provenance="none",
                        status="file_not_found",
                        error_message=api_exc.message,
                        latency_ms=_elapsed(),
                    )

                msg_lower = (api_exc.message or "").lower()
                is_auth_failure = (
                    api_exc.status_code in (401, 403)
                    or "authenticate with github" in msg_lower
                    or "installation not found" in msg_lower
                    or "credentials are not configured" in msg_lower
                    or "do not have access" in msg_lower
                )
                if partial_db_fallback is not None:
                    logger.warning(
                        "source_resolver_partial_db_fallback_used",
                        extra={
                            "repository_id": str(repo_uuid),
                            "file_path": candidate,
                            "github_error": api_exc.message,
                        },
                    )
                    return partial_db_fallback
                return SourceResolutionResult(
                    ok=False,
                    repository_id=repo_uuid,
                    file_path=candidate,
                    file_id=getattr(file_record, "id", None),
                    provenance="none",
                    status="github_auth_failed" if is_auth_failure else "github_retrieval_failed",
                    error_message=api_exc.message,
                    latency_ms=_elapsed(),
                )
            except TimeoutError:
                if partial_db_fallback is not None:
                    logger.warning(
                        "source_resolver_partial_db_fallback_used",
                        extra={"repository_id": str(repo_uuid), "file_path": candidate, "github_error": "timeout"},
                    )
                    return partial_db_fallback
                return SourceResolutionResult(
                    ok=False,
                    repository_id=repo_uuid,
                    file_path=candidate,
                    file_id=getattr(file_record, "id", None),
                    provenance="none",
                    status="timeout",
                    error_message=f"GitHub source retrieval timed out for '{candidate}'.",
                    latency_ms=_elapsed(),
                )
            except Exception as exc:  # noqa: BLE001
                if partial_db_fallback is not None:
                    logger.warning(
                        "source_resolver_partial_db_fallback_used",
                        extra={"repository_id": str(repo_uuid), "file_path": candidate, "github_error": str(exc)},
                    )
                    return partial_db_fallback
                return SourceResolutionResult(
                    ok=False,
                    repository_id=repo_uuid,
                    file_path=candidate,
                    file_id=getattr(file_record, "id", None),
                    provenance="none",
                    status="github_retrieval_failed",
                    error_message=redact(f"GitHub fallback failed for '{candidate}': {exc}"),
                    latency_ms=_elapsed(),
                )

            if resp.is_binary:
                return SourceResolutionResult(
                    ok=False,
                    repository_id=repo_uuid,
                    file_path=resp.path,
                    file_id=getattr(file_record, "id", None),
                    language=resp.language or getattr(file_record, "language", None),
                    commit_sha=resp.commit_sha,
                    ref=resp.ref,
                    is_binary=True,
                    from_cache=resp.from_cache,
                    provenance="none",
                    status="binary_file",
                    error_message=f"File '{resp.path}' is binary and cannot be inspected as source text.",
                    latency_ms=_elapsed(),
                )

            full_text = resp.content or ""
            full_lines = full_text.splitlines()
            total_lines = len(full_lines)

            if total_lines == 0:
                if start_line is not None and start_line > 1:
                    return SourceResolutionResult(
                        ok=False,
                        repository_id=repo_uuid,
                        file_path=resp.path,
                        file_id=getattr(file_record, "id", None),
                        language=resp.language or getattr(file_record, "language", None),
                        total_file_lines=0,
                        commit_sha=resp.commit_sha,
                        ref=resp.ref,
                        from_cache=resp.from_cache,
                        provenance="none",
                        status="line_range_out_of_bounds",
                        error_message=(
                            f"File '{resp.path}' is empty (0 lines); cannot read starting at line {start_line}."
                        ),
                        latency_ms=_elapsed(),
                    )
                return SourceResolutionResult(
                    ok=True,
                    repository_id=repo_uuid,
                    file_path=resp.path,
                    content="",
                    start_line=1,
                    end_line=0,
                    total_file_lines=0,
                    provenance="github_fallback",
                    status="ok",
                    file_id=getattr(file_record, "id", None),
                    language=resp.language or getattr(file_record, "language", None),
                    commit_sha=resp.commit_sha,
                    ref=resp.ref,
                    from_cache=resp.from_cache,
                    latency_ms=_elapsed(),
                )

            if start_line is not None and start_line > total_lines:
                return SourceResolutionResult(
                    ok=False,
                    repository_id=repo_uuid,
                    file_path=resp.path,
                    file_id=getattr(file_record, "id", None),
                    language=resp.language or getattr(file_record, "language", None),
                    total_file_lines=total_lines,
                    commit_sha=resp.commit_sha,
                    ref=resp.ref,
                    from_cache=resp.from_cache,
                    provenance="none",
                    status="line_range_out_of_bounds",
                    error_message=(
                        f"Requested start_line {start_line} exceeds file length ({total_lines} lines) "
                        f"for '{resp.path}'."
                    ),
                    latency_ms=_elapsed(),
                )

            if start_line is None and end_line is None:
                sliced_content = redact(full_text)
                req_start = 1
                actual_end = total_lines
            else:
                req_start = start_line or 1
                actual_end = min(end_line, total_lines) if end_line is not None else total_lines
                sliced_content = redact("\n".join(full_lines[req_start - 1 : actual_end]))

            return SourceResolutionResult(
                ok=True,
                repository_id=repo_uuid,
                file_path=resp.path,
                content=sliced_content,
                start_line=req_start,
                end_line=actual_end,
                total_file_lines=total_lines,
                provenance="github_fallback",
                status="ok",
                file_id=getattr(file_record, "id", None),
                language=getattr(resp, "language", None) or getattr(file_record, "language", None),
                commit_sha=getattr(resp, "commit_sha", None) or getattr(resp, "sha", None),
                ref=getattr(resp, "ref", None),
                from_cache=bool(getattr(resp, "from_cache", False)),
                latency_ms=_elapsed(),
            )

        # All candidates returned 404
        if partial_db_fallback is not None:
            logger.warning(
                "source_resolver_partial_db_fallback_used",
                extra={"repository_id": str(repo_uuid), "file_path": display_path, "github_error": "404"},
            )
            return partial_db_fallback
        err_detail = (
            last_api_error.message
            if last_api_error is not None
            else f"File '{display_path}' was not found in repository DB or GitHub."
        )
        return SourceResolutionResult(
            ok=False,
            repository_id=repo_uuid,
            file_path=display_path,
            file_id=getattr(file_record, "id", None),
            provenance="none",
            status="file_not_found",
            error_message=err_detail,
            latency_ms=_elapsed(),
        )
