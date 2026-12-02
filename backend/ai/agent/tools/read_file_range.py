"""
Repository Tool: read_file_range (task.md §10.2).

Inspects a specific line range within a repository file using indexed chunks
with deterministic path normalization, ambiguity protection, and authorized
GitHub source fallback when chunks are missing or incomplete.
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.secret_redaction import redact
from app.models.code_chunk import CodeChunk as DBCodeChunk
from app.models.repository_file import RepositoryFile as DBRepoFile
from indexer.chunker import reconstruct_file_from_chunks
from sqlalchemy import select

from ai.agent.db import run_db_query
from ai.agent.errors import AgentToolExecutionError
from ai.agent.policy import sanitize_relative_path, validate_line_range
from ai.agent.schemas import AgentEvidenceItem, AgentToolContext, AgentToolResult
from ai.retrieval.base import RepositoryIndexUnavailableError
from ai.agent.tools._source_resolution import (
    fetch_github_fallback,
    resolve_repository_file,
)

logger = logging.getLogger(__name__)

TOOL_NAME = "read_file_range"
TOOL_DESCRIPTION = (
    "Read a specific line range from a repository file (indexed chunks with GitHub fallback). "
    "Use this after search_code or get_symbol to inspect implementation details."
)
TOOL_PARAMETERS = {
    "type": "object",
    "properties": {
        "file_path": {
            "type": "string",
            "description": "Repository-relative file path (e.g. 'backend/app/api/v1/auth.py').",
        },
        "start_line": {
            "type": "integer",
            "description": "Starting line number (1-indexed, inclusive).",
        },
        "end_line": {
            "type": "integer",
            "description": "Ending line number (inclusive, maximum 150 lines from start_line).",
        },
    },
    "required": ["file_path", "start_line", "end_line"],
}


def _chunks_cover_span(
    chunks: list[Any],
    start_line: int,
    end_line: int,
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
    target_end = min(end_line, total_lines) if (isinstance(total_lines, int) and total_lines > 0) else end_line
    if target_end < req_start:
        return any(s_ln <= req_start <= e_ln for s_ln, e_ln in merged)

    overlapping = [(s_ln, e_ln) for s_ln, e_ln in merged if e_ln >= req_start and s_ln <= target_end]
    if not overlapping:
        return False

    if overlapping[0][0] > req_start + 1:
        return False
    if overlapping[-1][1] < target_end - 1:
        return False

    for (_, prev_end), (next_start, _) in zip(overlapping, overlapping[1:]):
        if next_start - prev_end - 1 > 2:
            return False
    return True


async def run_read_file_range(
    call_id: str,
    arguments: dict[str, Any],
    context: AgentToolContext,
) -> AgentToolResult:
    """Execute line-bounded file reading with indexed chunk reconstruction and GitHub fallback."""
    raw_path = arguments.get("file_path", "")
    raw_start = arguments.get("start_line", 1)
    raw_end = arguments.get("end_line", 1)

    clean_path = sanitize_relative_path(raw_path)
    start_line, end_line = validate_line_range(raw_start, raw_end)

    if context.db_session is None:
        msg = "Database session unavailable; cannot access repository files or GitHub fallback."
        return AgentToolResult(
            call_id=call_id,
            tool_name=TOOL_NAME,
            result={
                "file_path": clean_path,
                "content": None,
                "status": "retrieval_error",
                "message": msg,
            },
            is_error=True,
            error_message=msg,
        )

    try:
        # Fast-path exact match preserves direct SQL lookup efficiency and unit mock compatibility
        stmt = select(DBRepoFile).where(
            DBRepoFile.repository_id == context.repository_id,
            DBRepoFile.path == clean_path,
        )
        file_record = await run_db_query(context.db_session, stmt, scalar_one=True)
        repo_record = None

        if file_record is None:
            resolution = await resolve_repository_file(
                context.db_session,
                context.repository_id,
                clean_path,
            )
            repo_record = resolution.repo_record
            if resolution.is_ambiguous:
                msg = (
                    f"File path '{clean_path}' is ambiguous and matches multiple repository files: "
                    + ", ".join(resolution.ambiguity_candidates)
                )
                return AgentToolResult(
                    call_id=call_id,
                    tool_name=TOOL_NAME,
                    result={
                        "file_path": clean_path,
                        "content": None,
                        "status": "ambiguous_path",
                        "candidates": resolution.ambiguity_candidates,
                        "message": msg,
                    },
                    is_error=True,
                    error_message=msg,
                )
            file_record = resolution.file_record

        chunks: list[Any] = []
        if file_record is not None:
            stmt_chunks = (
                select(DBCodeChunk)
                .where(
                    DBCodeChunk.repository_id == context.repository_id,
                    DBCodeChunk.file_id == file_record.id,
                )
                .order_by(DBCodeChunk.start_line)
            )
            chunks = list(await run_db_query(context.db_session, stmt_chunks, scalar_one=False) or [])

            total_lines = int(getattr(file_record, "line_count", 0) or 0)
            target_end = min(end_line, total_lines) if total_lines > 0 else end_line

            if total_lines > 0 and start_line > total_lines:
                msg = f"Requested start_line {start_line} exceeds file length ({total_lines} lines) for '{file_record.path}'."
                return AgentToolResult(
                    call_id=call_id,
                    tool_name=TOOL_NAME,
                    result={
                        "file_path": file_record.path,
                        "start_line": start_line,
                        "end_line": end_line,
                        "total_file_lines": total_lines,
                        "status": "line_range_out_of_bounds",
                        "message": msg,
                    },
                    is_error=True,
                    error_message=msg,
                )

            if chunks and _chunks_cover_span(
                chunks,
                start_line,
                target_end,
                total_lines=total_lines if total_lines > 0 else None,
            ):
                reconstructed = redact(
                    reconstruct_file_from_chunks(
                        chunks,
                        start_line=start_line,
                        end_line=end_line,
                    )
                )
                if reconstructed or (total_lines == 0):
                    actual_end = target_end if total_lines > 0 else end_line
                    expected_state = getattr(context, "expected_index_state", None)
                    evidence = [
                        AgentEvidenceItem(
                            repository_id=str(context.repository_id),
                            source_type="file_read",
                            file_path=file_record.path,
                            start_line=start_line,
                            end_line=max(start_line, actual_end),
                            content=reconstructed,
                            file_id=str(file_record.id),
                            tool_name=TOOL_NAME,
                            retrieval_source="db_chunk",
                            total_file_lines=total_lines,
                            index_generation=getattr(expected_state, "active_index_generation", None),
                            source_revision=getattr(expected_state, "source_revision", None),
                        )
                    ]
                    return AgentToolResult(
                        call_id=call_id,
                        tool_name=TOOL_NAME,
                        result={
                            "status": "ok",
                            "file_path": file_record.path,
                            "start_line": start_line,
                            "end_line": actual_end,
                            "content": reconstructed,
                            "total_file_lines": total_lines,
                            "retrieval_source": "db_chunk",
                            "source_provenance": "db_chunk",
                        },
                        evidence=evidence,
                        is_error=False,
                    )

        # Missing file record, missing chunks, or uncovered span -> authorized GitHub fallback
        resolved_db_path = getattr(file_record, "path", None) if file_record is not None else None
        fb = await fetch_github_fallback(
            context,
            file_path=clean_path,
            start_line=start_line,
            end_line=end_line,
            repo_record=repo_record,
            resolved_db_path=resolved_db_path,
        )
        if fb.ok:
            ev_path = resolved_db_path or fb.file_path
            expected_state = getattr(context, "expected_index_state", None)
            evidence = [
                AgentEvidenceItem(
                    repository_id=str(context.repository_id),
                    source_type="file_read",
                    file_path=ev_path,
                    start_line=fb.start_line,
                    end_line=max(fb.start_line, fb.end_line),
                    content=fb.content or "",
                    file_id=str(file_record.id) if file_record is not None else None,
                    tool_name=TOOL_NAME,
                    retrieval_source="github_fallback",
                    total_file_lines=fb.total_file_lines,
                    index_generation=getattr(expected_state, "active_index_generation", None),
                    source_revision=fb.commit_sha or getattr(expected_state, "source_revision", None),
                )
            ]
            return AgentToolResult(
                call_id=call_id,
                tool_name=TOOL_NAME,
                result={
                    "status": "ok",
                    "file_path": ev_path,
                    "start_line": fb.start_line,
                    "end_line": fb.end_line,
                    "content": fb.content or "",
                    "total_file_lines": fb.total_file_lines,
                    "retrieval_source": "github_fallback",
                    "source_provenance": "github_fallback",
                },
                evidence=evidence,
                is_error=False,
            )

        failure_status = (
            "chunks_missing"
            if (file_record is not None and not chunks and fb.status == "github_fallback_unavailable")
            else fb.status
        )
        err_path = resolved_db_path or fb.file_path or clean_path
        err_msg = fb.error_message or f"Source content unavailable for '{err_path}'."
        return AgentToolResult(
            call_id=call_id,
            tool_name=TOOL_NAME,
            result={
                "file_path": err_path,
                "content": None,
                "status": failure_status,
                "chunks_missing": file_record is not None and not chunks,
                "message": err_msg,
            },
            is_error=True,
            error_message=err_msg,
        )

    except (AgentToolExecutionError, RepositoryIndexUnavailableError):
        raise
    except Exception as exc:
        logger.error("agent_tool_read_file_range_failed", extra={"error": str(exc), "file": clean_path})
        raise AgentToolExecutionError(f"Failed to read file range: {exc}") from exc
