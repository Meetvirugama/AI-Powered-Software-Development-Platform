"""
Repository Tool: get_symbol (task.md §10.3).

Inspects a specific function, class, or method symbol definition in the repository.
Supports safe path normalization, ambiguity detection, and authorized GitHub fallback
when code_chunks (or code_symbols for an unindexed file) are missing.
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.secret_redaction import redact
from app.models.code_chunk import CodeChunk as DBCodeChunk
from app.models.code_symbol import CodeSymbol as DBCodeSymbol
from app.models.repository_file import RepositoryFile as DBRepoFile
from indexer.chunker import reconstruct_file_from_chunks
from sqlalchemy import select

from ai.agent.db import run_db_query
from ai.agent.errors import AgentToolExecutionError
from ai.agent.policy import sanitize_relative_path, validate_symbol_name
from ai.agent.schemas import AgentEvidenceItem, AgentToolContext, AgentToolResult
from ai.retrieval.base import RepositoryIndexUnavailableError
from ai.agent.tools._source_resolution import (
    fetch_github_fallback,
    resolve_repository_file,
)

logger = logging.getLogger(__name__)

TOOL_NAME = "get_symbol"
TOOL_DESCRIPTION = (
    "Inspect a function, class, or method symbol definition in the repository. "
    "Returns definition signature, file location, line range, and relevant implementation excerpt."
)
TOOL_PARAMETERS = {
    "type": "object",
    "properties": {
        "symbol_name": {
            "type": "string",
            "description": "Exact name of the symbol (e.g. 'refresh_access_token', 'AuthService').",
        },
        "file_path": {
            "type": "string",
            "description": "Optional repository-relative file path to resolve ambiguity if multiple symbols share the name.",
        },
    },
    "required": ["symbol_name"],
}


async def run_get_symbol(
    call_id: str,
    arguments: dict[str, Any],
    context: AgentToolContext,
) -> AgentToolResult:
    """Retrieve code symbol definition and source excerpt."""
    raw_name = arguments.get("symbol_name", "")
    raw_path = arguments.get("file_path")

    clean_name = validate_symbol_name(raw_name)
    clean_path = sanitize_relative_path(raw_path) if raw_path else None

    if context.db_session is None:
        msg = "Database session unavailable; cannot look up symbols or GitHub fallback."
        return AgentToolResult(
            call_id=call_id,
            tool_name=TOOL_NAME,
            result={"symbol_name": clean_name, "found": False, "status": "retrieval_error", "message": msg},
            is_error=True,
            error_message=msg,
        )

    try:
        stmt = (
            select(DBCodeSymbol, DBRepoFile.path)
            .join(DBRepoFile, DBCodeSymbol.file_id == DBRepoFile.id)
            .where(
                DBCodeSymbol.repository_id == context.repository_id,
                DBCodeSymbol.name == clean_name,
            )
        )
        if clean_path:
            stmt = stmt.where(DBRepoFile.path == clean_path)

        rows = list(await run_db_query(context.db_session, stmt, scalar_one=False) or [])
        repo_record = None
        resolved_file_record = None

        if not rows and clean_path:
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
                        "symbol_name": clean_name,
                        "found": False,
                        "status": "ambiguous_path",
                        "candidates": resolution.ambiguity_candidates,
                        "message": msg,
                    },
                    is_error=True,
                    error_message=msg,
                )
            resolved_file_record = resolution.file_record
            if resolved_file_record is not None and resolved_file_record.path != clean_path:
                stmt_resolved = (
                    select(DBCodeSymbol, DBRepoFile.path)
                    .join(DBRepoFile, DBCodeSymbol.file_id == DBRepoFile.id)
                    .where(
                        DBCodeSymbol.repository_id == context.repository_id,
                        DBCodeSymbol.name == clean_name,
                        DBRepoFile.path == resolved_file_record.path,
                    )
                )
                rows = list(await run_db_query(context.db_session, stmt_resolved, scalar_one=False) or [])

        if not rows:
            # If a file_path was given and symbols weren't indexed in DB, attempt GitHub fallback + extraction
            if clean_path:
                resolved_db_path = (
                    getattr(resolved_file_record, "path", None)
                    if resolved_file_record is not None
                    else None
                )
                fb_file = await fetch_github_fallback(
                    context,
                    file_path=clean_path,
                    start_line=1,
                    end_line=2000,
                    repo_record=repo_record,
                    resolved_db_path=resolved_db_path,
                )
                if fb_file.ok and fb_file.content:
                    from scanner.detector import LanguageDetector
                    from scanner.extractor import SymbolExtractor
                    from scanner.symbols import FileInfo

                    detected_lang = LanguageDetector().detect(fb_file.file_path)
                    f_info = FileInfo(
                        path=fb_file.file_path,
                        size_bytes=len(fb_file.content.encode("utf-8")),
                        language=detected_lang,
                        is_binary=False,
                    )
                    extracted = SymbolExtractor().extract(f_info, fb_file.content)
                    matched_syms = [s for s in extracted if s.name == clean_name]
                    if matched_syms:
                        primary_sym = matched_syms[0]
                        all_lines = fb_file.content.splitlines()
                        s_ln = max(1, int(primary_sym.start_line or 1))
                        e_ln = min(len(all_lines), int(primary_sym.end_line or s_ln), s_ln + 149)
                        excerpt = redact("\n".join(all_lines[s_ln - 1 : e_ln]))
                        expected_state = getattr(context, "expected_index_state", None)
                        evidence = [
                            AgentEvidenceItem(
                                repository_id=str(context.repository_id),
                                source_type="symbol",
                                file_path=fb_file.file_path,
                                start_line=s_ln,
                                end_line=max(s_ln, e_ln),
                                symbol_name=primary_sym.name,
                                content=excerpt,
                                tool_name=TOOL_NAME,
                                retrieval_source="github_fallback",
                                total_file_lines=fb_file.total_file_lines,
                                index_generation=getattr(expected_state, "active_index_generation", None),
                                source_revision=fb_file.commit_sha or getattr(expected_state, "source_revision", None),
                            )
                        ]
                        return AgentToolResult(
                            call_id=call_id,
                            tool_name=TOOL_NAME,
                            result={
                                "status": "ok",
                                "found": True,
                                "symbol": {
                                    "symbol_id": str(primary_sym.id),
                                    "name": primary_sym.name,
                                    "kind": primary_sym.kind,
                                    "signature": primary_sym.signature,
                                    "file_path": fb_file.file_path,
                                    "start_line": s_ln,
                                    "end_line": e_ln,
                                },
                                "all_matches": None,
                                "source_excerpt": excerpt,
                                "retrieval_source": "github_fallback",
                                "source_provenance": "github_fallback",
                            },
                            evidence=evidence,
                            is_error=False,
                        )
                elif not fb_file.ok and fb_file.status in (
                    "github_auth_failed",
                    "github_retrieval_failed",
                    "github_fallback_unavailable",
                    "timeout",
                    "binary_file",
                    "ambiguous_path",
                    "file_not_found",
                    "retrieval_error",
                ):
                    failure_status = (
                        "chunks_missing"
                        if (resolved_file_record is not None and fb_file.status == "github_fallback_unavailable")
                        else fb_file.status
                    )
                    if failure_status == "file_not_found" and resolved_file_record is not None:
                        failure_status = "chunks_missing"
                    return AgentToolResult(
                        call_id=call_id,
                        tool_name=TOOL_NAME,
                        result={
                            "symbol_name": clean_name,
                            "file_path": fb_file.file_path,
                            "found": False,
                            "status": failure_status,
                            "message": fb_file.error_message,
                        },
                        is_error=True,
                        error_message=fb_file.error_message,
                    )

            msg = f"Symbol '{clean_name}' not found in indexed repository symbols."
            return AgentToolResult(
                call_id=call_id,
                tool_name=TOOL_NAME,
                result={
                    "symbol_name": clean_name,
                    "found": False,
                    "status": "symbol_not_found",
                    "message": msg,
                },
                is_error=True,
                error_message=msg,
            )

        # Primary candidate
        primary_row = rows[0]
        sym = primary_row[0] if isinstance(primary_row, tuple) else primary_row
        file_path = primary_row[1] if isinstance(primary_row, tuple) else ""

        # Fetch chunks to get source excerpt
        stmt_chunks = (
            select(DBCodeChunk)
            .where(
                DBCodeChunk.repository_id == context.repository_id,
                DBCodeChunk.file_id == sym.file_id,
            )
            .order_by(DBCodeChunk.start_line)
        )
        chunks = list(await run_db_query(context.db_session, stmt_chunks, scalar_one=False) or [])

        sym_end = min(int(sym.end_line), int(sym.start_line) + 149)
        retrieval_source = "db_chunk"
        total_file_lines: int | None = None
        excerpt = ""

        if chunks:
            excerpt = redact(
                reconstruct_file_from_chunks(
                    chunks,
                    start_line=sym.start_line,
                    end_line=sym_end,
                )
            )

        if not excerpt:
            fb = await fetch_github_fallback(
                context,
                file_path=file_path or (clean_path or ""),
                start_line=int(sym.start_line),
                end_line=sym_end,
                repo_record=repo_record,
                resolved_db_path=file_path or None,
            )
            if not fb.ok:
                candidate_info = {
                    "symbol_id": str(sym.id),
                    "name": sym.name,
                    "kind": sym.kind,
                    "signature": sym.signature,
                    "file_path": file_path,
                    "start_line": sym.start_line,
                    "end_line": sym.end_line,
                }
                failure_status = (
                    "chunks_missing"
                    if (not chunks and fb.status == "github_fallback_unavailable")
                    else fb.status
                )
                err_msg = fb.error_message or f"Source excerpt unavailable for symbol '{sym.name}' in '{file_path}'."
                return AgentToolResult(
                    call_id=call_id,
                    tool_name=TOOL_NAME,
                    result={
                        "found": True,
                        "symbol": candidate_info,
                        "source_excerpt": None,
                        "status": failure_status,
                        "message": err_msg,
                    },
                    is_error=True,
                    error_message=err_msg,
                )
            excerpt = fb.content or ""
            retrieval_source = "github_fallback"
            total_file_lines = fb.total_file_lines

        expected_state = getattr(context, "expected_index_state", None)
        ev_source_rev = (
            getattr(expected_state, "source_revision", None)
            if retrieval_source != "github_fallback"
            else (getattr(fb, "commit_sha", None) or getattr(expected_state, "source_revision", None))
        )
        evidence = [
            AgentEvidenceItem(
                repository_id=str(context.repository_id),
                source_type="symbol",
                file_path=file_path,
                start_line=sym.start_line,
                end_line=max(int(sym.start_line), sym_end),
                symbol_name=sym.name,
                content=excerpt,
                file_id=str(sym.file_id),
                tool_name=TOOL_NAME,
                retrieval_source=retrieval_source,
                total_file_lines=total_file_lines,
                index_generation=getattr(expected_state, "active_index_generation", None),
                source_revision=ev_source_rev,
            )
        ]

        candidate_list: list[dict[str, Any]] = []
        for r in rows:
            s_item = r[0] if isinstance(r, tuple) else r
            p_item = r[1] if isinstance(r, tuple) else ""
            candidate_list.append({
                "symbol_id": str(s_item.id),
                "name": s_item.name,
                "kind": s_item.kind,
                "signature": s_item.signature,
                "file_path": p_item,
                "start_line": s_item.start_line,
                "end_line": s_item.end_line,
            })

        return AgentToolResult(
            call_id=call_id,
            tool_name=TOOL_NAME,
            result={
                "status": "ok",
                "found": True,
                "symbol": candidate_list[0],
                "all_matches": candidate_list if len(candidate_list) > 1 else None,
                "source_excerpt": excerpt,
                "retrieval_source": retrieval_source,
                "source_provenance": retrieval_source,
            },
            evidence=evidence,
            is_error=False,
        )

    except (AgentToolExecutionError, RepositoryIndexUnavailableError):
        raise
    except Exception as exc:
        logger.error("agent_tool_get_symbol_failed", extra={"error": str(exc), "symbol": clean_name})
        raise AgentToolExecutionError(f"Failed to lookup symbol '{clean_name}': {exc}") from exc
