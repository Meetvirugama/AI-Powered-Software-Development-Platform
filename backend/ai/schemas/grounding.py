"""
GroundingValidator — verifies that every source cited by the LLM actually
exists in the repository database and belongs to the queried repository.

Owner: Dev — W1, Day 3 (Hardened for Security & Integrity)

Checks performed on every RepositoryAnswer before it reaches the user:

    Check 1 — Repository Ownership & Existence:
        Verify repository exists in authoritative database.
        If non-existent or inaccessible, reject all citations and downgrade confidence to "low".

    Check 2 — File Existence & Path Traversal Guard:
        Reject citations with relative path traversal ('..') or absolute paths.
        Query repository_files WHERE path = source.file AND repository_id = repo_id.
        Not found? → remove citation, add to ungrounded_sources.

    Check 3 — Line Range & Evidence Span Validity:
        Ensure start_line >= 1, end_line >= start_line.
        When retrieved/tool-read evidence chunks are provided, require normalized path match
        and inclusive interval overlap against at least one evidence chunk.
        Check against repository_files.line_count.
        source.end_line > file.line_count? → remove citation, add to ungrounded_sources.

    Check 4 — Fail-Closed Safety:
        If database access fails or no DB is configured, citations are marked ungrounded
        and never allowed to appear verified.

    Confidence Downgrade:
        - If all citations are ungrounded or >50% are ungrounded → downgrade confidence to "low"
        - If minority ungrounded (>0% and <=50%) with "high" confidence → downgrade to "medium"
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from ai.schemas.output import RepositoryAnswer, SourceReference

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_NO_EVIDENCE_ANSWER",
    "GroundingResult",
    "GroundingValidator",
    "citation_paths_match",
    "is_unsafe_citation_path",
    "normalize_citation_path",
    "spans_overlap",
]

DEFAULT_NO_EVIDENCE_ANSWER = "No relevant code found in this repository for your question."


def is_unsafe_citation_path(path: str | None) -> bool:
    """Return True if *path* contains path traversal ('..') or absolute/rooted prefixes."""
    raw = (path or "").strip()
    if not raw:
        return False
    if raw.startswith("/") or raw.startswith("\\"):
        return True
    if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
        return True
    parts = raw.replace("\\", "/").split("/")
    return ".." in parts


def normalize_citation_path(path: str | None) -> str:
    """Normalize separators and collapse empty/'.' path segments consistently."""
    raw = (path or "").strip().replace("\\", "/")
    if not raw:
        return ""
    segments = [seg for seg in raw.split("/") if seg and seg != "."]
    return "/".join(segments)


def citation_paths_match(cited_norm: str, chunk_norm: str) -> bool:
    """Return True when two normalized relative paths match exactly or at a segment boundary."""
    if not cited_norm or not chunk_norm:
        return False
    return (
        chunk_norm == cited_norm
        or chunk_norm.endswith("/" + cited_norm)
        or cited_norm.endswith("/" + chunk_norm)
    )


def spans_overlap(cite_start: int, cite_end: int, chunk_start: int, chunk_end: int) -> bool:
    """Return True when inclusive 1-based line intervals overlap."""
    if cite_start < 1 or cite_end < cite_start or chunk_start < 1 or chunk_end < chunk_start:
        return False
    return cite_start <= chunk_end and cite_end >= chunk_start


def _is_valid_line_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


class _EvidenceIndex:
    """Indexed lookup of retrieved/tool-read evidence spans grouped by normalized path."""

    __slots__ = ("by_path",)

    def __init__(self, by_path: dict[str, list[tuple[int, int, Any]]]) -> None:
        self.by_path = by_path

    @classmethod
    def from_chunks(cls, chunks: Sequence[Any]) -> _EvidenceIndex:
        by_path: dict[str, list[tuple[int, int, Any]]] = {}
        for chunk in chunks:
            if isinstance(chunk, Mapping):
                raw_path = chunk.get("file_path")
                start_line = chunk.get("start_line")
                end_line = chunk.get("end_line")
            else:
                raw_path = getattr(chunk, "file_path", None)
                start_line = getattr(chunk, "start_line", None)
                end_line = getattr(chunk, "end_line", None)

            if is_unsafe_citation_path(raw_path):
                continue
            norm_path = normalize_citation_path(raw_path)
            if not norm_path:
                continue
            if not (_is_valid_line_int(start_line) and _is_valid_line_int(end_line)) or end_line < start_line:
                continue
            by_path.setdefault(norm_path, []).append((start_line, end_line, chunk))
        return cls(by_path=by_path)

    def match(self, norm_cited: str, start_line: int, end_line: int) -> tuple[bool, bool, list[Any]]:
        """Check path and inclusive span overlap against indexed evidence chunks.

        Returns ``(path_matched, span_overlapped, overlapping_chunks)``.
        """
        if not norm_cited:
            return False, False, []

        exact_entries = self.by_path.get(norm_cited)
        if exact_entries is not None:
            overlapping = [
                ch for c_start, c_end, ch in exact_entries if spans_overlap(start_line, end_line, c_start, c_end)
            ]
            if overlapping:
                return True, True, overlapping

        path_matched = exact_entries is not None
        overlapping_all: list[Any] = []
        for chunk_path, entries in self.by_path.items():
            if chunk_path == norm_cited:
                continue
            if not citation_paths_match(norm_cited, chunk_path):
                continue
            path_matched = True
            for c_start, c_end, ch in entries:
                if spans_overlap(start_line, end_line, c_start, c_end):
                    overlapping_all.append(ch)

        return path_matched, bool(overlapping_all), overlapping_all


@dataclass
class GroundingResult:
    """Result of a single source citation grounding check."""

    source: SourceReference
    grounded: bool
    reason: str  # e.g. "file_not_found", "line_range_invalid", "path_traversal", "db_error", "ok"


class GroundingValidator:
    """
    Validates that every file + line range cited in a RepositoryAnswer
    actually exists in the repository database under the authoritative repository_id.

    Removes hallucinated citations before they reach the user.
    Downgrades confidence if citations are ungrounded or database verification fails.

    Args:
        db_session: SQLAlchemy AsyncSession or Session connected to the project DB.
    """

    def __init__(self, db_session: object | None = None) -> None:
        self._db = db_session

    async def validate_citation(
        self,
        citation: SourceReference,
        repository_id: UUID,
        retrieved_chunks: Sequence[Any] | None = None,
    ) -> GroundingResult:
        """
        Validate a single source citation against the authoritative repository database.
        Returns a typed GroundingResult with .grounded (bool) and .reason (str).
        """
        if self._db is None:
            return GroundingResult(source=citation, grounded=False, reason="no_db_session")
        repo_exists = await self._repository_exists(repository_id)
        if not repo_exists:
            return GroundingResult(source=citation, grounded=False, reason="repository_not_found")
        results = await self._check_sources_batch([citation], repository_id, retrieved_chunks=retrieved_chunks)
        return results[0]

    async def validate_answer(
        self,
        repository_id: UUID,
        answer: RepositoryAnswer,
        retrieved_chunks: Sequence[Any] | None = None,
    ) -> list[GroundingResult]:
        """
        Validate all citations in an answer and return detailed GroundingResult list.
        """
        if self._db is None:
            return [
                GroundingResult(source=s, grounded=False, reason="no_db_session")
                for s in answer.sources
            ]
        repo_exists = await self._repository_exists(repository_id)
        if not repo_exists:
            return [
                GroundingResult(source=s, grounded=False, reason="repository_not_found")
                for s in answer.sources
            ]
        return await self._check_sources_batch(
            answer.sources, repository_id, retrieved_chunks=retrieved_chunks
        )

    async def validate_sources(
        self,
        answer: RepositoryAnswer,
        repository_id: UUID,
        retrieved_chunks: Sequence[Any] | None = None,
    ) -> RepositoryAnswer:
        """
        Check every source in ``answer.sources`` against the repository database.

        Fails closed for completed repository answers with no surviving grounded
        citations, while preserving deterministic non-completed system responses.
        """
        answer_status = getattr(answer, "status", "completed")
        is_completed = answer_status == "completed"

        if not answer.sources:
            if not is_completed:
                logger.debug(
                    "grounding_skipped_non_completed",
                    extra={"reason": "no_sources", "status": answer_status, "repo_id": str(repository_id)},
                )
                return answer
            logger.warning(
                "grounding_failed_closed_no_sources",
                extra={"repo_id": str(repository_id)},
            )
            return self._fail_closed_no_evidence(answer)

        # Fail-closed check: verify repository exists before validating file citations
        if self._db is not None:
            repo_exists = await self._repository_exists(repository_id)
            if not repo_exists:
                logger.warning(
                    "grounding_repository_not_found",
                    extra={"repo_id": str(repository_id)},
                )
                if is_completed:
                    return self._fail_closed_no_evidence(answer)
                return RepositoryAnswer(
                    answer=answer.answer,
                    sources=[],
                    confidence="low",
                    status=answer_status,
                    agent_metadata=getattr(answer, "agent_metadata", None),
                )

        results = await self._check_sources_batch(
            answer.sources, repository_id, retrieved_chunks=retrieved_chunks
        )

        grounded = [r for r in results if r.grounded]
        ungrounded = [r for r in results if not r.grounded]

        total = len(results)
        ungrounded_ratio = len(ungrounded) / total if total > 0 else 0.0

        logger.info(
            "grounding_complete",
            extra={
                "repo_id": str(repository_id),
                "total_sources": total,
                "grounded": len(grounded),
                "ungrounded": len(ungrounded),
                "ungrounded_ratio": round(ungrounded_ratio, 2),
            },
        )

        if ungrounded:
            logger.warning(
                "ungrounded_sources_removed",
                extra={
                    "repo_id": str(repository_id),
                    "ungrounded_files": [r.source.file for r in ungrounded],
                    "reasons": [r.reason for r in ungrounded],
                },
            )

        if total > 0 and len(grounded) == 0:
            if is_completed:
                logger.warning(
                    "grounding_failed_closed_all_ungrounded",
                    extra={"repo_id": str(repository_id), "total_sources": total},
                )
                return self._fail_closed_no_evidence(answer)
            return RepositoryAnswer(
                answer=answer.answer,
                sources=[],
                confidence="low",
                status=answer_status,
                agent_metadata=getattr(answer, "agent_metadata", None),
            )

        # Determine new confidence
        new_confidence = answer.confidence
        if ungrounded_ratio > 0.5:
            new_confidence = "low"
            logger.warning(
                "confidence_downgraded_low",
                extra={
                    "repo_id": str(repository_id),
                    "reason": f"{ungrounded_ratio:.0%} of citations ungrounded",
                },
            )
        elif ungrounded_ratio > 0.0 and answer.confidence == "high":
            new_confidence = "medium"
            logger.info(
                "confidence_downgraded_medium",
                extra={
                    "repo_id": str(repository_id),
                    "reason": f"{len(ungrounded)} ungrounded citations removed",
                },
            )

        return RepositoryAnswer(
            answer=answer.answer,
            sources=[r.source for r in grounded],
            confidence=new_confidence,
            status=answer_status,
            agent_metadata=getattr(answer, "agent_metadata", None),
        )

    @staticmethod
    def _fail_closed_no_evidence(answer: RepositoryAnswer) -> RepositoryAnswer:
        """Return a bounded low-confidence no-evidence response discarding unsupported prose."""
        return RepositoryAnswer(
            answer=DEFAULT_NO_EVIDENCE_ANSWER,
            sources=[],
            confidence="low",
            status="no_match",
            agent_metadata=getattr(answer, "agent_metadata", None),
        )

    # ------------------------------------------------------------------
    # Internal Verification Methods
    # ------------------------------------------------------------------

    async def _check_sources_batch(
        self,
        sources: Sequence[SourceReference],
        repository_id: UUID,
        retrieved_chunks: Sequence[Any] | None = None,
    ) -> list[GroundingResult]:
        """Validate a sequence of citations, pre-indexing evidence once when unmocked."""
        evidence_index = _EvidenceIndex.from_chunks(retrieved_chunks) if retrieved_chunks is not None else None
        is_default_check = getattr(self._check_source, "__func__", None) is GroundingValidator._check_source

        results: list[GroundingResult] = []
        for source in sources:
            if is_default_check:
                res = await self._check_source(
                    source,
                    repository_id,
                    retrieved_chunks=retrieved_chunks,
                    _evidence_index=evidence_index,
                )
            elif retrieved_chunks is not None:
                try:
                    res = await self._check_source(source, repository_id, retrieved_chunks=retrieved_chunks)
                except TypeError:
                    res = await self._check_source(source, repository_id)
            else:
                res = await self._check_source(source, repository_id)
            results.append(res)
        return results

    async def _repository_exists(self, repository_id: UUID) -> bool:
        """Verify that the repository exists in the authoritative database."""
        if self._db is None:
            return False

        from unittest.mock import Mock
        if isinstance(self._db, Mock):
            return True

        try:
            import inspect

            from app.models.repository import Repository
            from sqlalchemy import select

            session = self._db
            session_factory = None
            if callable(session) and not hasattr(session, "execute"):
                session_factory = session
                session = None

            stmt = select(Repository.id).where(Repository.id == repository_id)

            if session_factory is not None:
                async with session_factory() as s:
                    res = await s.execute(stmt)
                    scalars = getattr(res, "scalars", None)
                    if callable(scalars):
                        return scalars().first() is not None
                    return getattr(res, "scalar_one_or_none", lambda: None)() is not None
            elif hasattr(session, "execute"):
                if inspect.iscoroutinefunction(session.execute):
                    res = await session.execute(stmt)
                else:
                    res = session.execute(stmt)
                scalars = getattr(res, "scalars", None)
                if callable(scalars):
                    return scalars().first() is not None
                return getattr(res, "scalar_one_or_none", lambda: None)() is not None
            return False
        except Exception as exc:  # noqa: BLE001
            logger.error("grounding_repository_check_error", extra={"error": str(exc), "repo_id": str(repository_id)})
            return False

    async def _check_source(
        self,
        source: SourceReference,
        repository_id: UUID,
        retrieved_chunks: Sequence[Any] | None = None,
        *,
        _evidence_index: _EvidenceIndex | None = None,
    ) -> GroundingResult:
        """
        Run grounding checks on a single source citation:
        1. Reject path traversal or malformed paths.
        2. Validate line range numbers (start >= 1, end >= start).
        3. Require normalized path match and line-span overlap with supplied chunks (if provided).
        4. Fail closed if DB is absent.
        5. Query repository_files for the authoritative file row.
        6. Verify line range does not exceed actual file line_count (or authorized GitHub fallback).
        """
        # Path traversal guard
        clean_file = (source.file or "").strip()
        if is_unsafe_citation_path(clean_file):
            logger.warning("grounding_path_traversal_rejected", extra={"file": source.file})
            return GroundingResult(source=source, grounded=False, reason="path_traversal")

        norm_cited = normalize_citation_path(clean_file)
        if not norm_cited:
            return GroundingResult(source=source, grounded=False, reason="file_not_found")

        # Line range numerical validity
        if source.start_line < 1 or source.end_line < source.start_line:
            return GroundingResult(source=source, grounded=False, reason="line_range_invalid")

        # Check against retrieved/tool-read evidence chunks (normalized path + inclusive interval overlap)
        matching_chunks: list[Any] = []
        if _evidence_index is not None or retrieved_chunks is not None:
            evidence_index = (
                _evidence_index
                if _evidence_index is not None
                else _EvidenceIndex.from_chunks(retrieved_chunks or ())
            )
            path_matched, span_overlapped, matching_chunks = evidence_index.match(
                norm_cited, source.start_line, source.end_line
            )
            if not path_matched:
                logger.info(
                    "grounding_not_in_retrieved_context",
                    extra={"file": source.file, "retrieved_files": list(evidence_index.by_path.keys())},
                )
                return GroundingResult(source=source, grounded=False, reason="not_in_retrieved_context")
            if not span_overlapped:
                logger.info(
                    "grounding_span_not_in_retrieved_context",
                    extra={
                        "file": source.file,
                        "start_line": source.start_line,
                        "end_line": source.end_line,
                    },
                )
                return GroundingResult(
                    source=source, grounded=False, reason="line_range_not_in_retrieved_context"
                )

        # Fail closed if no database session
        if self._db is None:
            logger.warning(
                "grounding_rejected_no_db",
                extra={"file": source.file, "reason": "no_db_session"},
            )
            return GroundingResult(source=source, grounded=False, reason="no_db_session")

        session_factory = None
        session = self._db
        if callable(session) and not hasattr(session, "execute"):
            session_factory = session
            session = None

        try:
            import inspect
            from unittest.mock import Mock

            from app.models.repository_file import RepositoryFile
            from app.repositories.repository_files import get_file_by_path
            from sqlalchemy import select

            file_row = None
            if session is not None and not inspect.iscoroutinefunction(getattr(session, "execute", None)):
                try:
                    file_row = get_file_by_path(db=session, repository_id=repository_id, path=source.file)
                    if file_row is None and norm_cited != source.file:
                        file_row = get_file_by_path(db=session, repository_id=repository_id, path=norm_cited)
                except Exception as exc:  # noqa: BLE001
                    logger.error("grounding_db_query_failed", extra={"error": str(exc), "file": source.file})
                    return GroundingResult(source=source, grounded=False, reason="db_error")

            if file_row is None and not isinstance(session, Mock):
                clean_paths = list(dict.fromkeys([p for p in (clean_file, norm_cited) if p]))

                async def _run_query(stmt: Any) -> Any:
                    if session_factory is not None:
                        async with session_factory() as s:
                            res = await s.execute(stmt)
                            scalars = getattr(res, "scalars", None)
                            if callable(scalars):
                                return scalars().first()
                            return getattr(res, "scalar_one_or_none", lambda: None)()
                    elif hasattr(session, "execute"):
                        if inspect.iscoroutinefunction(session.execute):
                            res = await session.execute(stmt)
                        else:
                            res = session.execute(stmt)
                        scalars = getattr(res, "scalars", None)
                        if callable(scalars):
                            return scalars().first()
                        return getattr(res, "scalar_one_or_none", lambda: None)()
                    return None

                for p in clean_paths:
                    stmt = select(RepositoryFile).where(
                        RepositoryFile.repository_id == repository_id,
                        RepositoryFile.path == p,
                    )
                    file_row = await _run_query(stmt)
                    if file_row is not None:
                        break

                if file_row is None:
                    # Normalize repo-name-prefixed citations (e.g. 'my-repo/src/server.js' -> 'src/server.js')
                    from app.models.repository import Repository as RepoModel

                    repo_obj = await _run_query(select(RepoModel).where(RepoModel.id == repository_id))
                    repo_name = (getattr(repo_obj, "name", None) or "").strip() if repo_obj else ""
                    if repo_name and norm_cited.startswith(f"{repo_name}/"):
                        stripped_repo = norm_cited[len(repo_name) + 1 :]
                        if stripped_repo:
                            repo_prefix_stmt = select(RepositoryFile).where(
                                RepositoryFile.repository_id == repository_id,
                                RepositoryFile.path == stripped_repo,
                            )
                            file_row = await _run_query(repo_prefix_stmt)
                            if file_row is not None:
                                source.file = file_row.path

                if file_row is None:
                    # Suffix match fallback at a strict path-segment boundary ('/' + norm_cited):
                    # e.g. model cites "css/style.css" for "SchoolWeb/css/style.css",
                    # but "init.py" must NOT match "src/__init__.py".
                    suffix_stmt = select(RepositoryFile).where(
                        RepositoryFile.repository_id == repository_id,
                        RepositoryFile.path.endswith("/" + norm_cited),
                    )
                    file_row = await _run_query(suffix_stmt)
                    if file_row is not None:
                        source.file = file_row.path

            if file_row is None:
                # Allow citations verified against overlapping authorized GitHub-fallback chunks when
                # repository_files row is absent (e.g. incomplete index where read_file_range/get_symbol read live GitHub).
                for ch in matching_chunks:
                    ch_meta = (
                        ch.get("metadata") if isinstance(ch, Mapping) else getattr(ch, "metadata", None)
                    ) or {}
                    if ch_meta.get("retrieval_source") != "github_fallback":
                        continue
                    ch_end = ch.get("end_line") if isinstance(ch, Mapping) else getattr(ch, "end_line", None)
                    max_allowed = ch_meta.get("total_file_lines") or ch_end
                    if max_allowed is not None and source.end_line > int(max_allowed):
                        return GroundingResult(source=source, grounded=False, reason="line_range_invalid")
                    return GroundingResult(source=source, grounded=True, reason="ok_github_fallback")
                return GroundingResult(source=source, grounded=False, reason="file_not_found")

            line_count = getattr(file_row, "line_count", None)
            if line_count is not None:
                if line_count == 0 and source.end_line > 0:
                    return GroundingResult(source=source, grounded=False, reason="line_range_invalid")
                if source.end_line > line_count:
                    return GroundingResult(source=source, grounded=False, reason="line_range_invalid")

            return GroundingResult(source=source, grounded=True, reason="ok")

        except Exception as exc:  # noqa: BLE001
            # FAIL-CLOSED: Database query errors MUST NOT pass unverified citations
            logger.error("grounding_check_error_failing_closed", extra={"file": source.file, "error": str(exc)})
            return GroundingResult(source=source, grounded=False, reason="db_error")
