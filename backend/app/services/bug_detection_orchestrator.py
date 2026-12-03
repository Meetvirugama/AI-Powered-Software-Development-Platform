"""End-to-end orchestration for Week 2 Day 3 Dedicated Bug Detection (`POST /repositories/{id}/detect-bugs`).

Owner: Yug — W2, Day 3 (Bug Detection API, Merging, Deduplication, Ranking & Grounding)

Implements the complete Day 3 requirements from `Docs/week2.md` §7 & §12 (Scenarios B & E):
1. Target & Symbol Resolution + Context Assembly (reuses `resolve_target_and_build_context`
   from `explanation_orchestrator.py` so file/symbol/range targets, caller edges, and project
   rules are resolved identically).
2. Deterministic Static Analysis (`BuiltinStaticBugScanner` + optional `app.state.static_bug_scanner`):
   - AST-based defect checks (off-by-one loop bounds `range(..., len(x) + 1)`, bare/swallowed
     exceptions, mutable default arguments, unclosed `open(...)` resource leaks).
   - Dangerous pattern checks (`eval`/`exec`, `subprocess(..., shell=True)`, SQL string interpolation).
   - Secret detection with mandatory value redaction (`[REDACTED]`) so secret values are never
     returned in API responses or logs.
   - Explicit AST parser error reporting in `missing_context` when source syntax is invalid.
3. AI Defect Detection (`app.state.bug_detection_service` / `LLMBugDetectionService`):
   - Prompt-injection boundary fencing (`<<<REPO_DATA_...>>>`) so malicious comments inside
     repository code are treated strictly as untrusted data.
   - 2-attempt JSON schema validation and repair loop.
4. Citation Grounding & Secret Redaction (`normalize_and_ground_findings`):
   - Rejects path-traversal citations (`../`), nonexistent files, and out-of-bounds line ranges.
   - Scrubs any raw secret literals from `evidence`, `description`, `title`, and `suggested_fix`.
5. Merging, Deduplication & Severity Ranking (`merge_and_deduplicate_findings`, `filter_and_rank_findings`):
   - Merges equivalent `STATIC` and `AI` findings (same file, overlapping line range, compatible
     category) into `source_type="COMBINED"` while preserving `rule_id`, combined evidence, and
     upgrading confidence.
   - Filters by `payload.min_severity` and ranks deterministically (`CRITICAL > HIGH > MEDIUM > LOW > INFO`).
6. Run History Persistence (`record_analysis_run`):
   - Persists `COMPLETED` runs (including structured `findings`) and `FAILED` runs separately
     so scan failures are never misrepresented as zero findings.
"""

from __future__ import annotations

import ast
import hashlib
import logging
import re
from typing import Any
from uuid import UUID

from ai.context.bug_context import BugContextExtractor, extract_bug_context
from ai.context.builder import (
    RepositoryFile as ContextRepoFile,
)
from ai.context.builder import (
    SymbolContext,
    TargetSnippet,
)
from ai.intelligence.related_files import RelatedFileDiscoveryService
from ai.intelligence.snapshot_manager import RepositoryIntelligenceSnapshotManager
from sqlalchemy.orm import Session

from app.core.errors import APIError, ErrorCode
from app.core.input_security import (
    UnsafePathError,
    require_safe_repo_path,
    validate_repo_relative_path,
)
from app.core.secret_redaction import redact as _shared_redact
from app.models.code_chunk import CodeChunk
from app.models.code_symbol import CodeSymbol
from app.models.repository import Repository
from app.models.repository_file import RepositoryFile
from app.models.symbol_edge import SymbolEdge
from app.schemas.analysis import (
    AnalysisSourceReference,
    BugDetectionRequest,
    BugFinding,
    ExplainCodeRequest,
    FindingSeverity,
)
from app.services.explanation_orchestrator import (
    ResolvedExplanationTarget,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Severity & Ranking Constants
# ---------------------------------------------------------------------------

SEVERITY_RANK: dict[str, int] = {
    "CRITICAL": 5,
    "HIGH": 4,
    "MEDIUM": 3,
    "LOW": 2,
    "INFO": 1,
}

SOURCE_TYPE_PRIORITY: dict[str, int] = {
    "COMBINED": 3,
    "STATIC": 2,
    "AI": 1,
}

CONFIDENCE_RANK: dict[str, int] = {
    "high": 3,
    "medium": 2,
    "low": 1,
}

_COMPATIBLE_CATEGORIES: dict[str, frozenset[str]] = {
    "off_by_one": frozenset({"off_by_one", "boundary_condition"}),
    "boundary_condition": frozenset({"off_by_one", "boundary_condition"}),
    "null_safety": frozenset({"null_safety"}),
    "unhandled_exception": frozenset({"unhandled_exception"}),
    "resource_leak": frozenset({"resource_leak"}),
    "race_condition": frozenset({"race_condition"}),
    "logic_error": frozenset({"logic_error"}),
    "security": frozenset({"security", "secrets"}),
    "secrets": frozenset({"secrets", "security"}),
    "supply_chain": frozenset({"supply_chain"}),
    "other": frozenset({"other"}),
}

# ---------------------------------------------------------------------------
# Secret Redaction Patterns (Aligned with Sukun's security_gate.py)
# ---------------------------------------------------------------------------

_SECRET_REDACTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_\-]{20,}")),
    ("groq_key", re.compile(r"\bgsk_[A-Za-z0-9]{20,}")),
    ("jina_key", re.compile(r"\bjina_[A-Za-z0-9_\-]{20,}\b")),
    ("gemini_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    (
        "private_key_block",
        re.compile(
            r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----[\s\S]*?-----END (?:[A-Z]+ )?PRIVATE KEY-----"
        ),
    ),
    (
        "private_key_header",
        re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"),
    ),
    (
        "credential_assignment",
        re.compile(
            r"(?i)(\b\w*(?:api_?key|secret|password|passwd|private_?key|access_?token|auth_?token)\w*[\x22\x27]?\s*[:=]\s*[\x22\x27])([^\x22\x27\s]{8,})([\x22\x27])"
        ),
    ),
)

_PLACEHOLDER_HINTS = re.compile(
    r"(?i)(\[REDACTED\]|<[^>]*>|\.\.\.|x{4,}|example|placeholder|changeme|your[_-]|dummy|fake|mock|"
    r"test|sample|os\.environ|getenv|settings\.|process\.env|\$\{|none|null|true|false)"
)

MAX_ANALYZABLE_FILE_BYTES = 1_048_576  # 1 MB ceiling


def resolve_bug_target_and_build_context(
    repository_id: UUID,
    repo: Repository | Any,
    payload: BugDetectionRequest | ExplainCodeRequest,
    db: Session | Any,
) -> ResolvedExplanationTarget:
    """
    Resolve target, extract defensive error-handling guards, load real caller/callee sources,
    and build a specialized Bug IntelligenceContext via BugContextExtractor.
    (Phase 1 implementation of task.md §6.1 / §9)
    """
    safe_path = require_safe_repo_path(payload.target.path)
    target = payload.target.model_copy(update={"path": safe_path})
    revision = target.revision or getattr(repo, "default_branch", None) or "main"
    missing_context: list[str] = []

    if getattr(db, "_is_mock_db", None) is True or not hasattr(
        db, "query"
    ):  # ISS-041: test-aware branch; pending DI refactor
        snippet = TargetSnippet(
            file_path=safe_path,
            content="",
            start_line=target.start_line or 1,
            end_line=target.end_line or (target.start_line or 1),
            symbol_name=target.symbol,
            language="text",
            revision=revision,
        )
        ctx = extract_bug_context(
            target=snippet,
            token_budget=payload.options.max_context_tokens,
            revision=revision,
        )
        return ResolvedExplanationTarget(
            target=target,
            revision=revision,
            file_record=None,
            resolved_symbol=None,
            code_content="",
            intelligence_context=ctx,
            missing_context=missing_context,
            indexed_paths={},
        )

    # -------------------------------------------------------------------------
    # Performance Optimization (Issue F-41 / #258):
    # Instead of querying ALL repository files into memory (full table scan),
    # we first check repository file existence in O(1) time and then perform an
    # indexed point lookup for the exact target file using (repository_id, path).
    # -------------------------------------------------------------------------
    try:
        repo_has_files = (
            db.query(RepositoryFile.id)
            .filter(RepositoryFile.repository_id == repository_id)
            .first()
            is not None
        )
    except Exception as exc:
        logger.error(
            "resolve_bug_target_db_error",
            extra={"repository_id": str(repository_id), "path": safe_path, "error": str(exc)},
        )
        raise APIError(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            "Database service is temporarily unavailable during target resolution.",
            retryable=True,
        ) from exc

    if not repo_has_files:
        sync_status = getattr(repo, "sync_status", None)
        if sync_status in ("NOT_SYNCED", "SYNCING"):
            raise APIError(
                409,
                ErrorCode.CONFLICT,
                f"Repository indexing is in progress or not yet synced (status: {sync_status}). Please wait for indexing to complete.",
            )
        raise APIError(
            404,
            ErrorCode.FILE_NOT_FOUND,
            f"Target file '{safe_path}' was not found in the indexed repository.",
        )

    # Point lookup for the specific target file using composite index
    try:
        file_record = (
            db.query(RepositoryFile)
            .filter(
                RepositoryFile.repository_id == repository_id,
                RepositoryFile.path == safe_path,
            )
            .first()
        )
    except Exception as exc:
        logger.error(
            "resolve_bug_target_db_error",
            extra={"repository_id": str(repository_id), "path": safe_path, "error": str(exc)},
        )
        raise APIError(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            "Database service is temporarily unavailable during target resolution.",
            retryable=True,
        ) from exc

    if file_record is None:
        raise APIError(
            404,
            ErrorCode.FILE_NOT_FOUND,
            f"Target file '{safe_path}' was not found in the indexed repository.",
        )

    if (file_record.size_bytes or 0) > MAX_ANALYZABLE_FILE_BYTES:
        raise APIError(
            413,
            ErrorCode.PAYLOAD_TOO_LARGE,
            "Target file exceeds the maximum analyzable size limit (1 MB).",
        )

    # -------------------------------------------------------------------------
    # Lightweight column projection for citation grounding:
    # We only select (path, line_count) tuples instead of full ORM models,
    # preventing massive memory consumption in repositories with many files.
    # -------------------------------------------------------------------------
    try:
        path_rows = (
            db.query(RepositoryFile.path, RepositoryFile.line_count)
            .filter(RepositoryFile.repository_id == repository_id)
            .all()
        )
        indexed_paths = {r.path: (r.line_count or 0) for r in path_rows}
    except Exception:
        indexed_paths = {safe_path: (file_record.line_count or 0)}

    # Fetch all symbols for this file
    try:
        file_symbols: list[CodeSymbol] = (
            db.query(CodeSymbol)
            .filter(
                CodeSymbol.repository_id == repository_id,
                CodeSymbol.file_id == file_record.id,
            )
            .order_by(CodeSymbol.start_line)
            .all()
        )
    except Exception as exc:
        logger.error(
            "resolve_bug_symbols_db_error",
            extra={"repository_id": str(repository_id), "path": safe_path, "error": str(exc)},
        )
        raise APIError(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            "Database service is temporarily unavailable while loading file symbols.",
            retryable=True,
        ) from exc

    resolved_symbol: CodeSymbol | None = None
    if target.symbol:
        matching_symbols = [s for s in file_symbols if s.name == target.symbol]
        if target.start_line is not None and len(matching_symbols) > 1:
            matching_symbols = [
                s for s in matching_symbols if s.start_line <= target.start_line <= s.end_line
            ] or matching_symbols

        if matching_symbols:
            resolved_symbol = matching_symbols[0]
            if target.start_line is None:
                target.start_line = resolved_symbol.start_line
            if target.end_line is None:
                target.end_line = resolved_symbol.end_line
        elif file_symbols and target.type == "symbol":
            raise APIError(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                f"Symbol '{target.symbol}' was not found in '{safe_path}'.",
            )
        else:
            missing_context.append(
                f"Symbol '{target.symbol}' could not be resolved from the AST index; using file/line range context."
            )

    line_count = file_record.line_count or 0
    if line_count > 0:
        if target.start_line is not None and target.start_line > line_count:
            raise APIError(
                400,
                ErrorCode.INVALID_REQUEST,
                f"start_line ({target.start_line}) exceeds file line count ({line_count}).",
            )
        if target.end_line is not None and target.end_line > line_count:
            raise APIError(
                400,
                ErrorCode.INVALID_REQUEST,
                f"end_line ({target.end_line}) exceeds file line count ({line_count}).",
            )

    try:
        file_chunks: list[CodeChunk] = (
            db.query(CodeChunk)
            .filter(
                CodeChunk.repository_id == repository_id,
                CodeChunk.file_id == file_record.id,
            )
            .order_by(CodeChunk.start_line)
            .all()
        )
    except Exception as exc:
        raise APIError(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            "Database service is temporarily unavailable while loading file chunks.",
            retryable=True,
        ) from exc

    eff_start = target.start_line or 1
    eff_end = target.end_line or (
        line_count if line_count > 0 else max((c.end_line for c in file_chunks), default=1)
    )

    selected_chunks = [
        c for c in file_chunks if c.end_line >= eff_start and c.start_line <= eff_end
    ]
    if not selected_chunks and file_chunks:
        selected_chunks = file_chunks

    from indexer.chunker import reconstruct_file_from_chunks

    code_content = reconstruct_file_from_chunks(
        selected_chunks,
        start_line=eff_start,
        end_line=eff_end,
    )
    if not code_content:
        missing_context.append(f"No indexed code chunks found for '{safe_path}'.")

    # Caller and Callee Real Source Retrieval (Phase 1 & 2 requirement)
    caller_sites: list[SymbolContext] = []
    related_types: list[SymbolContext] = []
    related_file_paths: list[str] = []

    scan_mode = getattr(payload, "scan_mode", "standard") or "standard"

    if scan_mode != "quick" and resolved_symbol:
        try:
            caller_edges = (
                db.query(SymbolEdge)
                .filter(
                    SymbolEdge.repository_id == repository_id,
                    SymbolEdge.target_symbol_id == resolved_symbol.id,
                    SymbolEdge.edge_type == "calls",
                )
                .limit(10)
                .all()
            )
            for edge in caller_edges:
                if edge.source_symbol_id is None:
                    continue
                caller_sym = (
                    db.query(CodeSymbol).filter(CodeSymbol.id == edge.source_symbol_id).first()
                )
                if caller_sym:
                    caller_chunk = (
                        db.query(CodeChunk)
                        .filter(
                            CodeChunk.repository_id == repository_id,
                            CodeChunk.file_id == caller_sym.file_id,
                            CodeChunk.start_line <= caller_sym.start_line,
                            CodeChunk.end_line >= caller_sym.end_line,
                        )
                        .first()
                    )
                    caller_file = (
                        db.query(RepositoryFile)
                        .filter(RepositoryFile.id == caller_sym.file_id)
                        .first()
                    )
                    caller_path = caller_file.path if caller_file else safe_path
                    content_snippet = (
                        caller_chunk.content if caller_chunk else (caller_sym.signature or "")
                    )
                    caller_sites.append(
                        SymbolContext(
                            name=caller_sym.name,
                            kind="caller",
                            file_path=caller_path,
                            start_line=caller_sym.start_line,
                            end_line=caller_sym.end_line,
                            content=content_snippet,
                            importance_score=float(
                                getattr(caller_sym, "importance_score", 0.0) or 0.0
                            ),
                        )
                    )
                    if caller_path not in related_file_paths and caller_path != safe_path:
                        related_file_paths.append(caller_path)
        except Exception as exc:
            logger.warning("failed_to_resolve_caller_sources", extra={"error": str(exc)})

    # Extract defensive guards using BugContextExtractor
    extractor = BugContextExtractor()
    defensive_guards = extractor.extract_error_handling_blocks(
        code_content,
        target_start_line=eff_start,
        target_end_line=eff_end,
        language=file_record.language or "python",
    )

    project_rules: list[str] = []
    if defensive_guards:
        project_rules.append("Defensive Guard Context: " + "; ".join(defensive_guards[:5]))

    # Also extract related files from snapshot if available (skip in quick mode)
    if scan_mode != "quick":
        try:
            snap_mgr = RepositoryIntelligenceSnapshotManager()
            snapshot = snap_mgr.load_latest_snapshot(repository_id)
            if snapshot:
                discovery_svc = RelatedFileDiscoveryService(snapshot=snapshot)
                discovered = discovery_svc.discover_related_files(
                    target_path=safe_path,
                    target_symbol=target.symbol,
                    snapshot=snapshot,
                    all_repo_files=list(indexed_paths.keys()),
                )
                for d in discovered:
                    if d.path not in related_file_paths and d.path != safe_path:
                        related_file_paths.append(d.path)
        except Exception as exc:
            logger.debug("Failed discovering related files for bug detection: %s", exc)

    # -------------------------------------------------------------------------
    # Bounded query for context assembly:
    # Instead of slicing all repo files, fetch at most 50 files with LIMIT 50.
    # In quick mode, only retain the target file to maximize performance.
    # -------------------------------------------------------------------------
    sample_repo_files: list[RepositoryFile] = []
    if scan_mode != "quick":
        try:
            sample_repo_files = (
                db.query(RepositoryFile)
                .filter(RepositoryFile.repository_id == repository_id)
                .order_by(RepositoryFile.path)
                .limit(50)
                .all()
            )
        except Exception:
            sample_repo_files = [file_record] if file_record else []
    else:
        sample_repo_files = [file_record] if file_record else []

    context_repo_files = [
        ContextRepoFile(
            id=str(f.id),
            path=f.path,
            language=f.language or "text",
            size_bytes=f.size_bytes or 0,
            line_count=f.line_count or 0,
        )
        for f in sample_repo_files
    ]

    target_snippet = TargetSnippet(
        file_path=safe_path,
        content=code_content,
        start_line=eff_start,
        end_line=eff_end,
        symbol_name=target.symbol,
        language=file_record.language or "text",
        revision=revision,
    )

    from ai.context.token_budget import resolve_constrained_context_budget
    from ai.prompts import load_prompt
    from ai.services.bug_detection_engine import _LLMBugFindingsEnvelope
    from app.core.config import get_settings

    settings = get_settings()
    effective_budget = payload.options.max_context_tokens or 6_000
    if scan_mode == "quick":
        effective_budget = min(effective_budget, 2_000)
    effective_budget = resolve_constrained_context_budget(
        requested_context_budget=effective_budget,
        system_prompt=load_prompt("bug_detection_system"),
        response_schema=_LLMBugFindingsEnvelope,
        tpm_budget=getattr(settings, "groq_tpm_budget", None),
        max_output_tokens=getattr(settings, "ai_max_output_tokens", 2048),
        provider=getattr(settings, "ai_primary_provider", None),
        model=getattr(settings, "groq_chat_model", None),
    )

    # Invoke specialized bug context extraction
    intelligence_context = extract_bug_context(
        target=target_snippet,
        source_code=code_content,
        caller_sites=caller_sites,
        related_types=related_types,
        repository_files=context_repo_files,
        project_rules=project_rules,
        token_budget=effective_budget,
        revision=revision,
    )

    for mc in intelligence_context.missing_context:
        missing_context.append(f"{mc.symbol_name or mc.file_path}: {mc.reason}")

    return ResolvedExplanationTarget(
        target=target,
        revision=revision,
        file_record=file_record,
        resolved_symbol=resolved_symbol,
        code_content=code_content,
        intelligence_context=intelligence_context,
        missing_context=missing_context,
        indexed_paths=indexed_paths,
        repo_files=sample_repo_files,
        related_files=related_file_paths,
    )


async def resolve_bug_target_and_build_context_async(
    repository_id: UUID,
    repo: Repository | Any,
    payload: BugDetectionRequest | ExplainCodeRequest,
    db: Session | Any,
    *,
    user_id: UUID | str | None = None,
    github_source_service: Any = None,
) -> ResolvedExplanationTarget:
    """Async Bug Hunter target resolution & context builder backed by shared ``SourceResolver``."""
    from app.core.database import run_db
    from app.services.source_resolver import SourceResolver

    safe_path = require_safe_repo_path(payload.target.path)
    target = payload.target.model_copy(update={"path": safe_path})
    revision = target.revision or getattr(repo, "default_branch", None) or "main"

    if getattr(db, "_is_mock_db", None) is True or not hasattr(db, "query"):
        return resolve_bug_target_and_build_context(repository_id, repo, payload, db)

    if not hasattr(db, "execute") or type(db).__module__.startswith("unittest.mock"):
        return await run_db(
            db, resolve_bug_target_and_build_context, repository_id, repo, payload, db
        )

    effective_user_id = user_id or getattr(repo, "user_id", None)
    resolver = SourceResolver(db, github_source_service=github_source_service)
    missing_context: list[str] = []

    try:
        path_info = await resolver.resolve_path_metadata(
            repository_id,
            safe_path,
            user_id=effective_user_id,
            check_ownership=True,
            preloaded_repo=repo,
        )
    except Exception as exc:
        logger.error(
            "resolve_bug_target_db_error",
            extra={"repository_id": str(repository_id), "path": safe_path, "error": str(exc)},
        )
        raise APIError(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            "Database service is temporarily unavailable during target resolution.",
            retryable=True,
        ) from exc

    if path_info.repo_record is None:
        raise APIError(
            404,
            ErrorCode.REPOSITORY_NOT_FOUND,
            "Repository does not exist or you do not have access.",
        )

    if path_info.is_ambiguous:
        amb_msg = (
            f"Target path '{safe_path}' is ambiguous and matches multiple repository files: "
            + ", ".join(path_info.ambiguity_candidates)
        )
        empty_snippet = TargetSnippet(
            file_path=safe_path,
            content="",
            start_line=target.start_line or 1,
            end_line=target.end_line or (target.start_line or 1),
            symbol_name=target.symbol,
            language="text",
            revision=revision,
        )
        empty_ctx = extract_bug_context(
            target=empty_snippet,
            token_budget=payload.options.max_context_tokens,
            revision=revision,
        )
        return ResolvedExplanationTarget(
            target=target,
            revision=revision,
            file_record=None,
            resolved_symbol=None,
            code_content="",
            intelligence_context=empty_ctx,
            missing_context=[amb_msg],
            indexed_paths={},
            source_provenance="none",
            source_resolution_status="ambiguous_path",
            source_error_message=amb_msg,
        )

    file_record = path_info.file_record
    resolved_path = path_info.resolved_path or safe_path
    target = target.model_copy(update={"path": resolved_path})

    if file_record is not None and (file_record.size_bytes or 0) > MAX_ANALYZABLE_FILE_BYTES:
        raise APIError(
            413,
            ErrorCode.PAYLOAD_TOO_LARGE,
            "Target file exceeds the maximum analyzable size limit (1 MB).",
        )

    def _load_db_metadata() -> tuple[bool, dict[str, int], list[CodeSymbol]]:
        has_files = (
            db.query(RepositoryFile.id)
            .filter(RepositoryFile.repository_id == repository_id)
            .first()
            is not None
        )
        try:
            path_rows = (
                db.query(RepositoryFile.path, RepositoryFile.line_count)
                .filter(RepositoryFile.repository_id == repository_id)
                .all()
            )
            paths_map = {r.path: (r.line_count or 0) for r in path_rows}
        except Exception:
            paths_map = (
                {resolved_path: (file_record.line_count or 0)} if file_record is not None else {}
            )

        syms: list[CodeSymbol] = []
        if file_record is not None:
            syms = (
                db.query(CodeSymbol)
                .filter(
                    CodeSymbol.repository_id == repository_id,
                    CodeSymbol.file_id == file_record.id,
                )
                .order_by(CodeSymbol.start_line)
                .all()
            )
        return has_files, paths_map, syms

    try:
        repo_has_files, indexed_paths, file_symbols = await run_db(db, _load_db_metadata)
    except Exception as exc:
        logger.error(
            "resolve_bug_symbols_db_error",
            extra={"repository_id": str(repository_id), "path": resolved_path, "error": str(exc)},
        )
        raise APIError(
            503,
            ErrorCode.SERVICE_UNAVAILABLE,
            "Database service is temporarily unavailable while loading file symbols.",
            retryable=True,
        ) from exc

    resolved_symbol: CodeSymbol | None = None
    if target.symbol and file_symbols:
        matching_symbols = [s for s in file_symbols if s.name == target.symbol]
        if target.start_line is not None and len(matching_symbols) > 1:
            matching_symbols = [
                s for s in matching_symbols if s.start_line <= target.start_line <= s.end_line
            ] or matching_symbols
        if matching_symbols:
            resolved_symbol = matching_symbols[0]
            if target.start_line is None:
                target.start_line = resolved_symbol.start_line
            if target.end_line is None:
                target.end_line = resolved_symbol.end_line
        elif target.type == "symbol":
            raise APIError(
                404,
                ErrorCode.RESOURCE_NOT_FOUND,
                f"Symbol '{target.symbol}' was not found in '{resolved_path}'.",
            )
        else:
            missing_context.append(
                f"Symbol '{target.symbol}' could not be resolved from the AST index; using file/line range context."
            )

    if file_record is not None:
        line_count = file_record.line_count or 0
        if line_count > 0:
            if target.start_line is not None and target.start_line > line_count:
                raise APIError(
                    400,
                    ErrorCode.INVALID_REQUEST,
                    f"start_line ({target.start_line}) exceeds file line count ({line_count}).",
                )
            if target.end_line is not None and target.end_line > line_count:
                raise APIError(
                    400,
                    ErrorCode.INVALID_REQUEST,
                    f"end_line ({target.end_line}) exceeds file line count ({line_count}).",
                )

    src_res = await resolver.read(
        repository_id,
        resolved_path,
        user_id=effective_user_id,
        start_line=target.start_line,
        end_line=target.end_line,
        ref=target.revision,
        allow_github_fallback=True,
        include_raw_for_static_scan=True,
        preloaded_repo=path_info.repo_record,
        preloaded_file=file_record,
    )

    if src_res.status in ("invalid_path", "invalid_range", "line_range_out_of_bounds"):
        raise APIError(
            400,
            ErrorCode.INVALID_REQUEST,
            src_res.error_message or f"Invalid target parameters for '{resolved_path}'.",
        )
    if src_res.status == "unauthorized":
        raise APIError(
            404,
            ErrorCode.REPOSITORY_NOT_FOUND,
            src_res.error_message or "Repository does not exist or you do not have access.",
        )
    if src_res.status == "file_not_found" and repo_has_files and file_record is None:
        raise APIError(
            404,
            ErrorCode.FILE_NOT_FOUND,
            src_res.error_message
            or f"Target file '{resolved_path}' was not found in the indexed repository.",
        )

    code_content = (src_res.content or "") if src_res.ok else ""
    if not src_res.ok or not code_content.strip():
        reason = src_res.error_message or (
            f"Target file '{resolved_path}' is empty and has no source code to analyze."
            if src_res.ok
            else f"Source code unavailable for '{resolved_path}' ({src_res.status})."
        )
        missing_context.append(reason)
        empty_snippet = TargetSnippet(
            file_path=resolved_path,
            content="",
            start_line=target.start_line or 1,
            end_line=target.end_line or (target.start_line or 1),
            symbol_name=target.symbol,
            language=(file_record.language if file_record else None) or src_res.language or "text",
            revision=src_res.commit_sha or src_res.ref or revision,
        )
        empty_ctx = extract_bug_context(
            target=empty_snippet,
            token_budget=payload.options.max_context_tokens,
            revision=src_res.commit_sha or src_res.ref or revision,
        )
        return ResolvedExplanationTarget(
            target=target,
            revision=src_res.commit_sha or src_res.ref or revision,
            file_record=file_record,
            resolved_symbol=resolved_symbol,
            code_content="",
            intelligence_context=empty_ctx,
            missing_context=list(dict.fromkeys(missing_context)),
            indexed_paths=indexed_paths,
            source_provenance="none",
            source_resolution_status=src_res.status if not src_res.ok else "empty_file",
            source_error_message=reason,
        )

    if len(code_content.encode("utf-8")) > MAX_ANALYZABLE_FILE_BYTES:
        raise APIError(
            413,
            ErrorCode.PAYLOAD_TOO_LARGE,
            "Target file exceeds the maximum analyzable size limit (1 MB).",
        )

    resolved_path = src_res.file_path or resolved_path
    target = target.model_copy(update={"path": resolved_path})
    total_lines = src_res.total_file_lines or len(code_content.splitlines()) or 1
    indexed_paths[resolved_path] = max(indexed_paths.get(resolved_path, 0), total_lines)
    eff_start = target.start_line or src_res.start_line or 1
    eff_end = target.end_line or src_res.end_line or total_lines
    resolved_revision = src_res.commit_sha or src_res.ref or revision
    scan_mode = getattr(payload, "scan_mode", "standard") or "standard"
    lang_str = (file_record.language if file_record else None) or src_res.language or "python"

    def _build_bug_enrichment() -> tuple[
        list[SymbolContext], list[str], list[RepositoryFile], str | None
    ]:
        c_sites: list[SymbolContext] = []
        rel_paths: list[str] = []
        raw_static_src: str | None = None

        if src_res.provenance == "db_chunk" and file_record is not None:
            try:
                from indexer.chunker import reconstruct_file_from_chunks

                raw_chunks = (
                    db.query(CodeChunk)
                    .filter(
                        CodeChunk.repository_id == repository_id,
                        CodeChunk.file_id == file_record.id,
                    )
                    .order_by(CodeChunk.start_line)
                    .all()
                )
                if raw_chunks:
                    sel_chunks = [
                        c for c in raw_chunks if c.end_line >= eff_start and c.start_line <= eff_end
                    ] or raw_chunks
                    raw_static_src = (
                        reconstruct_file_from_chunks(
                            sel_chunks,
                            start_line=eff_start,
                            end_line=eff_end,
                        )
                        or None
                    )
            except Exception as exc:
                logger.debug("Failed loading unredacted chunks for static scan: %s", exc)

        if scan_mode != "quick" and resolved_symbol:
            try:
                caller_edges = (
                    db.query(SymbolEdge)
                    .filter(
                        SymbolEdge.repository_id == repository_id,
                        SymbolEdge.target_symbol_id == resolved_symbol.id,
                        SymbolEdge.edge_type == "calls",
                    )
                    .limit(10)
                    .all()
                )
                for edge in caller_edges:
                    if edge.source_symbol_id is None:
                        continue
                    caller_sym = (
                        db.query(CodeSymbol).filter(CodeSymbol.id == edge.source_symbol_id).first()
                    )
                    if caller_sym:
                        caller_chunk = (
                            db.query(CodeChunk)
                            .filter(
                                CodeChunk.repository_id == repository_id,
                                CodeChunk.file_id == caller_sym.file_id,
                                CodeChunk.start_line <= caller_sym.start_line,
                                CodeChunk.end_line >= caller_sym.end_line,
                            )
                            .first()
                        )
                        caller_file = (
                            db.query(RepositoryFile)
                            .filter(RepositoryFile.id == caller_sym.file_id)
                            .first()
                        )
                        caller_path = caller_file.path if caller_file else resolved_path
                        content_snippet = (
                            caller_chunk.content if caller_chunk else (caller_sym.signature or "")
                        )
                        c_sites.append(
                            SymbolContext(
                                name=caller_sym.name,
                                kind="caller",
                                file_path=caller_path,
                                start_line=caller_sym.start_line,
                                end_line=caller_sym.end_line,
                                content=content_snippet,
                                importance_score=float(
                                    getattr(caller_sym, "importance_score", 0.0) or 0.0
                                ),
                            )
                        )
                        if caller_path not in rel_paths and caller_path != resolved_path:
                            rel_paths.append(caller_path)
            except Exception as exc:
                logger.warning("failed_to_resolve_caller_sources", extra={"error": str(exc)})

        if scan_mode != "quick":
            try:
                snap_mgr = RepositoryIntelligenceSnapshotManager()
                snapshot = snap_mgr.load_latest_snapshot(repository_id)
                if snapshot:
                    discovery_svc = RelatedFileDiscoveryService(snapshot=snapshot)
                    discovered = discovery_svc.discover_related_files(
                        target_path=resolved_path,
                        target_symbol=target.symbol,
                        snapshot=snapshot,
                        all_repo_files=list(indexed_paths.keys()),
                    )
                    for d in discovered:
                        if d.path not in rel_paths and d.path != resolved_path:
                            rel_paths.append(d.path)
            except Exception as exc:
                logger.debug("Failed discovering related files for bug detection: %s", exc)

        sample_files: list[RepositoryFile] = []
        if scan_mode != "quick":
            try:
                sample_files = (
                    db.query(RepositoryFile)
                    .filter(RepositoryFile.repository_id == repository_id)
                    .order_by(RepositoryFile.path)
                    .limit(50)
                    .all()
                )
            except Exception:
                sample_files = [file_record] if file_record else []
        else:
            sample_files = [file_record] if file_record else []

        return c_sites, rel_paths, sample_files, raw_static_src

    caller_sites, related_file_paths, sample_repo_files, enrichment_static_src = await run_db(db, _build_bug_enrichment)
    static_scan_content = getattr(src_res, "raw_content", None) or enrichment_static_src

    extractor = BugContextExtractor()
    defensive_guards = extractor.extract_error_handling_blocks(
        code_content,
        target_start_line=eff_start,
        target_end_line=eff_end,
        language=lang_str,
    )
    project_rules: list[str] = []
    if defensive_guards:
        project_rules.append("Defensive Guard Context: " + "; ".join(defensive_guards[:5]))

    context_repo_files = [
        ContextRepoFile(
            id=str(f.id),
            path=f.path,
            language=f.language or "text",
            size_bytes=f.size_bytes or 0,
            line_count=f.line_count or 0,
        )
        for f in sample_repo_files
    ]

    target_snippet = TargetSnippet(
        file_path=resolved_path,
        content=code_content,
        start_line=eff_start,
        end_line=eff_end,
        symbol_name=target.symbol,
        language=lang_str or "text",
        revision=resolved_revision,
    )

    from ai.context.token_budget import resolve_constrained_context_budget
    from ai.prompts import load_prompt
    from ai.services.bug_detection_engine import _LLMBugFindingsEnvelope
    from app.core.config import get_settings

    settings = get_settings()
    effective_budget = payload.options.max_context_tokens or 6_000
    if scan_mode == "quick":
        effective_budget = min(effective_budget, 2_000)
    effective_budget = resolve_constrained_context_budget(
        requested_context_budget=effective_budget,
        system_prompt=load_prompt("bug_detection_system"),
        response_schema=_LLMBugFindingsEnvelope,
        tpm_budget=getattr(settings, "groq_tpm_budget", None),
        max_output_tokens=getattr(settings, "ai_max_output_tokens", 2048),
        provider=getattr(settings, "ai_primary_provider", None),
        model=getattr(settings, "groq_chat_model", None),
    )

    intelligence_context = extract_bug_context(
        target=target_snippet,
        source_code=code_content,
        caller_sites=caller_sites,
        related_types=[],
        repository_files=context_repo_files,
        project_rules=project_rules,
        token_budget=effective_budget,
        revision=resolved_revision,
    )

    for mc in intelligence_context.missing_context:
        missing_context.append(f"{mc.symbol_name or mc.file_path}: {mc.reason}")

    return ResolvedExplanationTarget(
        target=target,
        revision=resolved_revision,
        file_record=file_record,
        resolved_symbol=resolved_symbol,
        code_content=code_content,
        intelligence_context=intelligence_context,
        missing_context=list(dict.fromkeys(missing_context)),
        indexed_paths=indexed_paths,
        repo_files=sample_repo_files,
        related_files=related_file_paths,
        source_provenance=src_res.provenance,
        source_resolution_status=src_res.status,
        static_scan_content=static_scan_content,
    )


def redact_secrets_in_text(text: str | None) -> str:
    """Redact raw credential literals from finding descriptions, evidence, or fixes."""
    if not text:
        return ""
    redacted = text
    for name, pattern in _SECRET_REDACTION_PATTERNS:
        if name == "credential_assignment":

            def _repl_assign(match: re.Match[str]) -> str:
                prefix, val, suffix = match.group(1), match.group(2), match.group(3)
                if _PLACEHOLDER_HINTS.search(val):
                    return match.group(0)
                return f"{prefix}[REDACTED]{suffix}"

            redacted = pattern.sub(_repl_assign, redacted)
        else:
            redacted = pattern.sub("[REDACTED]", redacted)
    # Security (W2 Day 3, Sukun): also apply the shared platform redactor, which
    # covers more formats (Google/Groq keys, .env-style KEY=value, URL credentials,
    # Bearer tokens) and does not skip values just because they contain words
    # like "test" or "sample".
    return _shared_redact(redacted)


def sanitize_finding_secrets(finding: BugFinding) -> BugFinding:
    """Ensure no field of a BugFinding exposes a raw secret literal."""
    return finding.model_copy(
        update={
            "title": redact_secrets_in_text(finding.title),
            "description": redact_secrets_in_text(finding.description),
            "evidence": redact_secrets_in_text(finding.evidence),
            "suggested_fix": (
                redact_secrets_in_text(finding.suggested_fix)
                if finding.suggested_fix is not None
                else None
            ),
        }
    )


# ---------------------------------------------------------------------------
# Built-in Deterministic AST & Pattern Static Bug Scanner
# ---------------------------------------------------------------------------


class BuiltinStaticBugScanner:
    """Deterministic AST and dangerous-pattern static scanner for repository targets.

    Works standalone or alongside Devu's external `StaticBugScanner` adapter.
    Detects:
    - AST001 (`off_by_one`, HIGH): `range(..., len(seq) + 1)` indexing `seq`
    - AST002 (`unhandled_exception`, MEDIUM): bare `except:` or swallowed `except Exception: pass`
    - AST003 (`logic_error`, MEDIUM): mutable default arguments (`list`, `dict`, `set`)
    - AST004 (`resource_leak`, MEDIUM): `open(...)` outside `with` context manager without `.close()`
    - B307 (`security`, CRITICAL): dangerous `eval(...)` or `exec(...)`
    - B602 (`security`, HIGH): `subprocess` call with `shell=True`
    - B608 (`security`, HIGH): SQL query constructed via f-string / string interpolation
    - SEC001 (`security`, CRITICAL): hardcoded credential/API key (redacted in output)
    """

    def scan(
        self,
        *,
        file_path: str,
        code_content: str,
        language: str = "Python",
        base_start_line: int = 1,
        revision: str | None = None,
        repository_id: str | None = None,
    ) -> tuple[list[BugFinding], list[str]]:
        """Run deterministic static checks and return `(findings, parser_warnings)`."""
        findings: list[BugFinding] = []
        warnings: list[str] = []

        if not code_content or not code_content.strip():
            return findings, warnings

        lines = code_content.splitlines()

        # 1. Line-by-line secret and dangerous-pattern checks (all languages)
        for offset, raw_line in enumerate(lines):
            line_no = base_start_line + offset
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith("//"):
                continue

            # Secret check (never expose raw secret value!)
            for pat_name, pat in _SECRET_REDACTION_PATTERNS:
                m = pat.search(raw_line)
                if not m:
                    continue
                matched_val = m.group(2) if pat_name == "credential_assignment" else m.group(0)
                if _PLACEHOLDER_HINTS.search(matched_val) or _PLACEHOLDER_HINTS.search(raw_line):
                    continue
                findings.append(
                    BugFinding(
                        id=f"static-sec-{line_no}",
                        category="security",
                        severity="CRITICAL",
                        title=f"Hardcoded secret or credential detected ({pat_name})",
                        description=(
                            "A hardcoded credential or secret token appears in source code. "
                            "Credentials committed to source control risk unauthorized access."
                        ),
                        source_reference=AnalysisSourceReference(
                            repository_id=repository_id,
                            file_path=file_path,
                            start_line=line_no,
                            end_line=line_no,
                            revision=revision,
                        ),
                        evidence=redact_secrets_in_text(stripped),
                        suggested_fix="Move the secret to an environment variable or secret manager and rotate the key.",
                        confidence="high",
                        is_uncertain=False,
                        source_type="STATIC",
                        rule_id="SEC001",
                    )
                )
                break

            # SQL string interpolation check (B608)
            if re.search(
                r"(?i)f[\x22\x27]\s*(?:SELECT|INSERT|UPDATE|DELETE)\b.*\{",
                raw_line,
            ):
                findings.append(
                    BugFinding(
                        id=f"static-b608-{line_no}",
                        category="security",
                        severity="HIGH",
                        title="Potential SQL injection via f-string interpolation",
                        description=(
                            "SQL statement is constructed using Python f-string interpolation, "
                            "allowing untrusted values to alter query structure."
                        ),
                        source_reference=AnalysisSourceReference(
                            repository_id=repository_id,
                            file_path=file_path,
                            start_line=line_no,
                            end_line=line_no,
                            revision=revision,
                        ),
                        evidence=redact_secrets_in_text(stripped),
                        suggested_fix="Use parameterized queries with bound parameters (e.g. `:param` or `?`).",
                        confidence="high",
                        is_uncertain=False,
                        source_type="STATIC",
                        rule_id="B608",
                    )
                )

        # 2. Python AST structural checks
        is_python = language.lower() in ("python", "py", "text") or file_path.endswith(".py")
        if is_python and file_path.endswith(".py"):
            try:
                tree = ast.parse(code_content, filename=file_path)
                findings.extend(
                    self._run_python_ast_checks(
                        tree,
                        lines=lines,
                        file_path=file_path,
                        base_start_line=base_start_line,
                        revision=revision,
                        repository_id=repository_id,
                    )
                )
            except SyntaxError as exc:
                err_line = (
                    (base_start_line + (exc.lineno or 1) - 1) if exc.lineno else base_start_line
                )
                warnings.append(f"AST parser error in '{file_path}' at line {err_line}: {exc.msg}.")

        # 3. Structural ASTBugAnalyzer integration (Prit's AST rules: AST-NULL-001, AST-ITER-001,
        #    AST-LOGIC-001, AST-SHADOW-001, AST-UNREACH-001, AST-ASYNC-001, AST-COMP-001, & JS/TS rules)
        try:
            from scanner.ast_rules import ASTBugAnalyzer

            ast_result = ASTBugAnalyzer().analyze_code(
                content=code_content,
                file_path=file_path,
                language=language if language and language.lower() != "text" else None,
            )
            cat_map = {
                "null_dereference": "null_safety",
                "null_safety": "null_safety",
                "off_by_one": "off_by_one",
                "boundary_condition": "boundary_condition",
                "unhandled_exception": "unhandled_exception",
                "resource_leak": "resource_leak",
                "race_condition": "race_condition",
                "logic_error": "logic_error",
                "security": "security",
            }
            skip_duplicate_rules = {
                "AST-RES-001",
                "AST-EXC-001",
                "AST-ARG-001",
                "AST-SEC-001",
                "AST-BOUND-001",
                "AST-SYNTAX-001",
            }
            for idx, af in enumerate(ast_result.findings):
                if af.rule_id in skip_duplicate_rules and file_path.endswith(".py"):
                    continue
                sev_upper = str(af.severity or "MEDIUM").upper()
                if sev_upper not in SEVERITY_RANK:
                    sev_upper = "MEDIUM"
                mapped_cat = cat_map.get(str(af.category or "").lower(), "logic_error")
                s_ln = base_start_line + max(0, int(af.line_number or 1) - 1)
                e_ln = base_start_line + max(0, int(af.end_line or af.line_number or 1) - 1)
                findings.append(
                    BugFinding(
                        id=f"static-{af.rule_id.lower()}-{s_ln}-{idx}",
                        category=mapped_cat,
                        severity=sev_upper,  # type: ignore[arg-type]
                        title=redact_secrets_in_text(af.message.split(".")[0] or af.rule_id),
                        description=redact_secrets_in_text(af.message),
                        source_reference=AnalysisSourceReference(
                            repository_id=repository_id,
                            file_path=file_path,
                            start_line=s_ln,
                            end_line=e_ln,
                            revision=revision,
                            symbol_name=af.enclosing_symbol,
                        ),
                        evidence=redact_secrets_in_text(af.evidence or af.message),
                        suggested_fix=redact_secrets_in_text(af.remediation)
                        if af.remediation
                        else None,
                        confidence=af.confidence
                        if af.confidence in ("high", "medium", "low")
                        else "high",  # type: ignore[arg-type]
                        is_uncertain=False,
                        source_type="STATIC",
                        rule_id=af.rule_id,
                    )
                )
        except Exception as ast_exc:
            logger.debug("ASTBugAnalyzer supplemental check skipped for %s: %s", file_path, ast_exc)

        return findings, warnings

    def _run_python_ast_checks(
        self,
        tree: ast.AST,
        *,
        lines: list[str],
        file_path: str,
        base_start_line: int,
        revision: str | None,
        repository_id: str | None,
    ) -> list[BugFinding]:
        ast_findings: list[BugFinding] = []
        with_open_calls: set[int] = set()

        for node in ast.walk(tree):
            if isinstance(node, ast.With):
                for item in node.items:
                    if isinstance(item.context_expr, ast.Call):
                        with_open_calls.add(id(item.context_expr))

        def _line_text(lineno: int) -> str:
            idx = lineno - 1
            if 0 <= idx < len(lines):
                return redact_secrets_in_text(lines[idx].strip())
            return "source line"

        for node in ast.walk(tree):
            # AST001: Off-by-one loop `for i in range(..., len(seq) + 1):`
            if isinstance(node, ast.For) and isinstance(node.iter, ast.Call):
                func = node.iter.func
                if isinstance(func, ast.Name) and func.id == "range" and node.iter.args:
                    upper = node.iter.args[-1]
                    if (
                        isinstance(upper, ast.BinOp)
                        and isinstance(upper.op, ast.Add)
                        and isinstance(upper.right, ast.Constant)
                        and upper.right.value == 1
                        and isinstance(upper.left, ast.Call)
                        and isinstance(upper.left.func, ast.Name)
                        and upper.left.func.id == "len"
                    ):
                        start_ln = base_start_line + (node.lineno - 1)
                        end_ln = base_start_line + (getattr(node, "end_lineno", node.lineno) - 1)
                        ast_findings.append(
                            BugFinding(
                                id=f"static-ast001-{start_ln}",
                                category="off_by_one",
                                severity="HIGH",
                                title="Off-by-one loop upper bound `len(...) + 1`",
                                description=(
                                    "Loop iterates up to `len(...) + 1`, which includes index `len(seq)` "
                                    "and causes an `IndexError` when indexing a 0-indexed sequence."
                                ),
                                source_reference=AnalysisSourceReference(
                                    repository_id=repository_id,
                                    file_path=file_path,
                                    start_line=start_ln,
                                    end_line=end_ln,
                                    revision=revision,
                                ),
                                evidence=_line_text(node.lineno),
                                suggested_fix="Use `range(len(seq))` instead of `range(..., len(seq) + 1)`.",
                                confidence="high",
                                is_uncertain=False,
                                source_type="STATIC",
                                rule_id="AST001",
                            )
                        )

            # AST002: Bare except or swallowed exception (`except ...: pass`)
            if isinstance(node, ast.ExceptHandler):
                is_bare = node.type is None
                is_pass_only = len(node.body) == 1 and isinstance(node.body[0], ast.Pass)
                if is_bare or is_pass_only:
                    start_ln = base_start_line + (node.lineno - 1)
                    end_ln = base_start_line + (getattr(node, "end_lineno", node.lineno) - 1)
                    ast_findings.append(
                        BugFinding(
                            id=f"static-ast002-{start_ln}",
                            category="unhandled_exception",
                            severity="MEDIUM",
                            title="Swallowed or bare exception handler",
                            description=(
                                "Exception handler catches errors without logging, handling, or re-raising, "
                                "which can mask runtime failures and corrupt program state."
                            ),
                            source_reference=AnalysisSourceReference(
                                repository_id=repository_id,
                                file_path=file_path,
                                start_line=start_ln,
                                end_line=end_ln,
                                revision=revision,
                            ),
                            evidence=_line_text(node.lineno),
                            suggested_fix="Catch specific exception types and log or re-raise the error.",
                            confidence="high",
                            is_uncertain=False,
                            source_type="STATIC",
                            rule_id="AST002",
                        )
                    )

            # AST003: Mutable default arguments in function definitions
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defaults = list(node.args.defaults) + [
                    d for d in node.args.kw_defaults if d is not None
                ]
                if any(isinstance(d, (ast.List, ast.Dict, ast.Set)) for d in defaults):
                    start_ln = base_start_line + (node.lineno - 1)
                    ast_findings.append(
                        BugFinding(
                            id=f"static-ast003-{start_ln}",
                            category="logic_error",
                            severity="MEDIUM",
                            title=f"Mutable default argument in function `{node.name}`",
                            description=(
                                f"Function `{node.name}` uses a mutable literal (`[]`, `{{}}`, or `set()`) "
                                "as a default parameter value, which persists state across calls."
                            ),
                            source_reference=AnalysisSourceReference(
                                repository_id=repository_id,
                                file_path=file_path,
                                start_line=start_ln,
                                end_line=start_ln,
                                revision=revision,
                                symbol_name=node.name,
                            ),
                            evidence=_line_text(node.lineno),
                            suggested_fix="Default the parameter to `None` and initialize a new collection inside the function.",
                            confidence="high",
                            is_uncertain=False,
                            source_type="STATIC",
                            rule_id="AST003",
                        )
                    )

            # B307 / B602 / AST004 on Call nodes
            if isinstance(node, ast.Call):
                start_ln = base_start_line + (getattr(node, "lineno", 1) - 1)
                end_ln = base_start_line + (
                    getattr(node, "end_lineno", getattr(node, "lineno", 1)) - 1
                )
                if isinstance(node.func, ast.Name) and node.func.id in ("eval", "exec"):
                    ast_findings.append(
                        BugFinding(
                            id=f"static-b307-{start_ln}",
                            category="security",
                            severity="CRITICAL",
                            title=f"Dangerous use of `{node.func.id}()`",
                            description=f"Calling `{node.func.id}()` on dynamic input enables arbitrary code execution.",
                            source_reference=AnalysisSourceReference(
                                repository_id=repository_id,
                                file_path=file_path,
                                start_line=start_ln,
                                end_line=end_ln,
                                revision=revision,
                            ),
                            evidence=_line_text(getattr(node, "lineno", 1)),
                            suggested_fix="Replace `eval()`/`exec()` with `ast.literal_eval()` or safe parsing.",
                            confidence="high",
                            is_uncertain=False,
                            source_type="STATIC",
                            rule_id="B307",
                        )
                    )
                elif (
                    isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "subprocess"
                    and any(
                        kw.arg == "shell"
                        and isinstance(kw.value, ast.Constant)
                        and kw.value.value is True
                        for kw in node.keywords
                    )
                ):
                    ast_findings.append(
                        BugFinding(
                            id=f"static-b602-{start_ln}",
                            category="security",
                            severity="HIGH",
                            title="Subprocess invocation with `shell=True`",
                            description="Running subprocess commands with `shell=True` exposes command injection risks.",
                            source_reference=AnalysisSourceReference(
                                repository_id=repository_id,
                                file_path=file_path,
                                start_line=start_ln,
                                end_line=end_ln,
                                revision=revision,
                            ),
                            evidence=_line_text(getattr(node, "lineno", 1)),
                            suggested_fix="Pass command arguments as a list with `shell=False`.",
                            confidence="high",
                            is_uncertain=False,
                            source_type="STATIC",
                            rule_id="B602",
                        )
                    )
                elif (
                    isinstance(node.func, ast.Name)
                    and node.func.id == "open"
                    and id(node) not in with_open_calls
                ):
                    ast_findings.append(
                        BugFinding(
                            id=f"static-ast004-{start_ln}",
                            category="resource_leak",
                            severity="MEDIUM",
                            title="File opened without a `with` context manager",
                            description=(
                                "`open()` is called outside a `with` block; if an exception occurs before "
                                "`.close()`, the file descriptor may leak."
                            ),
                            source_reference=AnalysisSourceReference(
                                repository_id=repository_id,
                                file_path=file_path,
                                start_line=start_ln,
                                end_line=end_ln,
                                revision=revision,
                            ),
                            evidence=_line_text(getattr(node, "lineno", 1)),
                            suggested_fix="Wrap `open(...)` in a `with open(...) as f:` context manager.",
                            confidence="medium",
                            is_uncertain=True,
                            source_type="STATIC",
                            rule_id="AST004",
                        )
                    )

        return ast_findings


# ---------------------------------------------------------------------------
# Grounding, Deduplication, Merging & Ranking Functions
# ---------------------------------------------------------------------------

_VALID_SOURCE_TYPES = frozenset({"STATIC", "AI", "COMBINED", "HYBRID"})

_VULNERABILITY_TITLES = {
    "sql_injection": "SQL injection: untrusted input reaches a database query",
    "command_injection": "Command injection: untrusted input reaches an OS command",
    "code_injection": "Code injection: untrusted input is evaluated as code",
    "path_traversal": "Path traversal: untrusted input controls a file path",
    "ssrf": "Server-side request forgery: untrusted input controls an outbound URL",
    "xss": "Cross-site scripting: untrusted input rendered without escaping",
}


def _candidate_title(data: dict[str, Any], meta: dict[str, Any]) -> str:
    """Human-readable title for detector candidates that only carry a rule id."""
    msg = data.get("message") or meta.get("message")
    if msg:
        return str(msg)[:300]
    vuln = meta.get("vulnerability_type")
    if vuln in _VULNERABILITY_TITLES:
        return _VULNERABILITY_TITLES[vuln]
    rule_id = data.get("rule_id")
    if rule_id:
        try:
            from scanner.rule_registry import RuleRegistry

            rule = RuleRegistry.get_instance().get(str(rule_id))
            if rule is not None and getattr(rule, "name", None):
                return str(rule.name)[:300]
        except Exception:  # registry is optional here
            pass
    if meta.get("secret_type"):
        return f"Hardcoded secret detected: {meta['secret_type']}"[:300]
    evidence = str(data.get("evidence") or "").strip()
    if evidence:
        first = re.split(r"(?<=[.!?])\s", evidence, maxsplit=1)[0]
        return first[:300]
    return str(rule_id or data.get("category") or "Potential defect")[:300]


def normalize_and_ground_findings(
    raw_items: list[Any],
    *,
    repository_id: UUID,
    resolved: ResolvedExplanationTarget,
    default_source_type: str | None = None,
) -> tuple[list[BugFinding], int]:
    """Validate, redact secrets, and ground each finding against indexed repository files.

    Returns `(grounded_findings, dropped_ungrounded_count)`.
    """
    grounded: list[BugFinding] = []
    dropped = 0

    for idx, item in enumerate(raw_items):
        if isinstance(item, BugFinding):
            finding = item
        elif isinstance(item, dict):
            data = dict(item)
            meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
            if not data.get("id"):
                data["id"] = f"finding-{idx + 1}"
            if default_source_type and not data.get("source_type"):
                data["source_type"] = default_source_type
            # Discovery engines label candidates TAINT / CONFIG / CHANGE_RISK /
            # SEMGREP / OSV ..., which are not valid FindingSourceType values.
            # Passing them through made BugFinding validation raise and the whole
            # detect-bugs request fail with "invalid output schema" whenever a
            # taint flow existed. They are deterministic detectors, so they are
            # STATIC findings; the specific engine is kept in provenance.
            raw_source = str(data.get("source_type") or "").upper()
            if raw_source and raw_source not in _VALID_SOURCE_TYPES:
                data["source_type"] = "STATIC"
                data.setdefault("provenance", f"static_rule:{raw_source.lower()}")
            if "title" not in data:
                data["title"] = _candidate_title(data, meta)
            if "category" not in data or not data["category"]:
                data["category"] = (
                    meta.get("category")
                    or data.get("rule_id")
                    or data.get("issue_type")
                    or "security"
                )
            if data.get("severity") and isinstance(data["severity"], str):
                data["severity"] = data["severity"].upper()
            else:
                sev = data.get("level") or meta.get("severity") or "MEDIUM"
                data["severity"] = str(sev).upper()
            if "title" not in data:
                data["title"] = (
                    data.get("message")
                    or data.get("rule_id")
                    or data.get("category")
                    or "Potential defect"
                )
            if "description" not in data:
                data["description"] = (
                    data.get("message")
                    or meta.get("message")
                    or data.get("explanation")
                    or data.get("evidence")
                    or data["title"]
                )
            if "evidence" not in data:
                data["evidence"] = (
                    data.get("snippet")
                    or data.get("code")
                    or data.get("line_content")
                    or meta.get("evidence")
                    or data["description"]
                )
            if "suggested_fix" not in data and (
                "remediation" in data or "fix" in data or "remediation" in meta
            ):
                data["suggested_fix"] = (
                    data.get("remediation") or data.get("fix") or meta.get("remediation")
                )
            if "source_reference" not in data:
                fp = (
                    data.get("file_path")
                    or data.get("file")
                    or data.get("path")
                    or resolved.target.path
                )
                s_ln = data.get("start_line") or data.get("line") or data.get("line_number")
                e_ln = data.get("end_line") or meta.get("end_line") or s_ln
                data["source_reference"] = {
                    "file_path": fp,
                    "start_line": s_ln,
                    "end_line": e_ln,
                    "symbol_name": data.get("symbol_name")
                    or data.get("symbol")
                    or meta.get("enclosing_symbol"),
                    "revision": data.get("revision") or resolved.revision,
                }
            finding = BugFinding.model_validate(data)
        else:
            finding = BugFinding.model_validate(item)

        if default_source_type and finding.source_type not in ("STATIC", "AI", "COMBINED"):
            finding = finding.model_copy(update={"source_type": default_source_type})

        # 1. Path traversal guard on finding source_reference.file_path
        try:
            clean_path = validate_repo_relative_path(finding.source_reference.file_path)
        except UnsafePathError:
            dropped += 1
            continue

        s_line = finding.source_reference.start_line
        e_line = finding.source_reference.end_line
        if s_line is not None and e_line is not None and s_line > e_line:
            s_line, e_line = min(s_line, e_line), max(s_line, e_line)

        # 2. Ground against indexed_paths when repository files exist in DB
        if resolved.indexed_paths:
            if clean_path not in resolved.indexed_paths and clean_path != resolved.target.path:
                dropped += 1
                continue
            max_lines = resolved.indexed_paths.get(clean_path, 0)
            if max_lines > 0:
                if s_line is not None and s_line > max_lines:
                    dropped += 1
                    continue
                if e_line is not None and e_line > max_lines:
                    dropped += 1
                    continue

        # 3. Provenance & metadata computation (B-16)
        prov = finding.provenance or (
            "static_rule"
            if finding.source_type == "STATIC"
            else ("combined" if finding.source_type == "COMBINED" else "llm")
        )
        ev_hash = finding.evidence_hash or (
            hashlib.sha256(finding.evidence.strip().encode("utf-8")).hexdigest()[:16]
            if finding.evidence
            else None
        )
        dedup_key = (
            finding.deduplication_key
            or f"{clean_path}:{s_line or 0}-{e_line or 0}:{str(finding.category).lower()}:{finding.rule_id or 'ai'}"
        )
        rule_ver = finding.rule_version or ("1.0.0" if finding.rule_id else None)

        # 4. Severity inflation guard (B-16)
        sev = finding.severity
        if (
            finding.source_type == "AI"
            and (finding.is_uncertain or finding.confidence == "low")
            and sev == "CRITICAL"
        ):
            sev = "MEDIUM"

        updated_ref = finding.source_reference.model_copy(
            update={
                "repository_id": str(repository_id),
                "file_path": clean_path,
                "start_line": s_line,
                "end_line": e_line,
                "revision": resolved.revision or finding.source_reference.revision,
            }
        )
        finding = finding.model_copy(
            update={
                "source_reference": updated_ref,
                "severity": sev,
                "provenance": prov,
                "evidence_hash": ev_hash,
                "deduplication_key": dedup_key,
                "rule_version": rule_ver,
            }
        )
        finding = sanitize_finding_secrets(finding)
        grounded.append(finding)

    return grounded, dropped


def _lines_overlap(
    a: AnalysisSourceReference, b: AnalysisSourceReference, tolerance: int = 2
) -> bool:
    """Return True if two source references point to overlapping or adjacent lines in the same file."""
    if a.file_path != b.file_path:
        return False
    if a.start_line is None or b.start_line is None:
        return a.start_line == b.start_line and a.end_line == b.end_line
    a_start = a.start_line
    a_end = a.end_line or a_start
    b_start = b.start_line
    b_end = b.end_line or b_start
    return (a_start - tolerance) <= b_end and (b_start - tolerance) <= a_end


def _categories_compatible(cat_a: str, cat_b: str) -> bool:
    if cat_a == cat_b:
        return True
    allowed = _COMPATIBLE_CATEGORIES.get(cat_a, frozenset({cat_a}))
    return cat_b in allowed


def _merge_two_findings(primary: BugFinding, secondary: BugFinding) -> BugFinding:
    """Merge two equivalent findings, preserving both origins (`COMBINED`) when static + AI match."""
    origins = {primary.source_type, secondary.source_type}
    if origins == {"STATIC", "AI"} or "COMBINED" in origins:
        merged_source_type = "COMBINED"
        merged_provenance = "combined"
        merged_confidence = "high"
        merged_uncertain = False

        # B-16 Guard: Never elevate severity solely because an LLM labels it high.
        # If static rule categorized the defect as INFO or LOW, an LLM finding must not inflate it.
        static_f = (
            primary
            if primary.source_type == "STATIC"
            else (secondary if secondary.source_type == "STATIC" else None)
        )
        ai_f = (
            primary
            if primary.source_type == "AI"
            else (secondary if secondary.source_type == "AI" else None)
        )
        if (
            static_f
            and ai_f
            and static_f.severity in ("INFO", "LOW")
            and ai_f.severity in ("HIGH", "CRITICAL")
        ):
            higher_sev = static_f.severity
        else:
            higher_sev = (
                primary.severity
                if SEVERITY_RANK.get(primary.severity, 0)
                >= SEVERITY_RANK.get(secondary.severity, 0)
                else secondary.severity
            )
    else:
        merged_source_type = primary.source_type
        merged_provenance = primary.provenance or (
            "static_rule" if merged_source_type == "STATIC" else "llm"
        )
        merged_confidence = (
            primary.confidence
            if CONFIDENCE_RANK.get(primary.confidence, 0)
            >= CONFIDENCE_RANK.get(secondary.confidence, 0)
            else secondary.confidence
        )
        merged_uncertain = primary.is_uncertain and secondary.is_uncertain
        higher_sev = (
            primary.severity
            if SEVERITY_RANK.get(primary.severity, 0) >= SEVERITY_RANK.get(secondary.severity, 0)
            else secondary.severity
        )

    if "SEC001" in (primary.rule_id, secondary.rule_id):
        rule_id = "SEC001"
    else:
        rule_id = primary.rule_id or secondary.rule_id

    chosen_category = primary.category
    if chosen_category == "secrets" and secondary.category == "security":
        chosen_category = "security"
    elif chosen_category in ("other", "logic_error") and secondary.category not in (
        "other",
        "logic_error",
    ):
        chosen_category = secondary.category

    if secondary.evidence and secondary.evidence not in primary.evidence:
        if primary.evidence in secondary.evidence:
            merged_evidence = secondary.evidence
        else:
            merged_evidence = f"{primary.evidence} | Corroborating evidence: {secondary.evidence}"
    else:
        merged_evidence = primary.evidence

    merged_desc = (
        primary.description
        if len(primary.description) >= len(secondary.description)
        else secondary.description
    )
    merged_fix = primary.suggested_fix or secondary.suggested_fix
    if (
        primary.suggested_fix
        and secondary.suggested_fix
        and len(secondary.suggested_fix) > len(primary.suggested_fix)
    ):
        merged_fix = secondary.suggested_fix

    s_lines = [
        x
        for x in (primary.source_reference.start_line, secondary.source_reference.start_line)
        if x is not None
    ]
    e_lines = [
        x
        for x in (primary.source_reference.end_line, secondary.source_reference.end_line)
        if x is not None
    ]
    s_min = min(s_lines) if s_lines else None
    e_max = max(e_lines) if e_lines else None
    merged_ref = primary.source_reference.model_copy(
        update={
            "start_line": s_min,
            "end_line": e_max,
            "symbol_name": primary.source_reference.symbol_name
            or secondary.source_reference.symbol_name,
            "revision": primary.source_reference.revision or secondary.source_reference.revision,
        }
    )

    merged_hash = primary.evidence_hash or secondary.evidence_hash
    if not merged_hash and merged_evidence:
        merged_hash = hashlib.sha256(merged_evidence.strip().encode("utf-8")).hexdigest()[:16]

    merged_dedup_key = f"{primary.source_reference.file_path}:{s_min or 0}-{e_max or 0}:{str(chosen_category).lower()}:{rule_id or 'combined'}"

    return primary.model_copy(
        update={
            "category": chosen_category,
            "severity": higher_sev,
            "description": redact_secrets_in_text(merged_desc),
            "source_reference": merged_ref,
            "evidence": redact_secrets_in_text(merged_evidence),
            "suggested_fix": redact_secrets_in_text(merged_fix) if merged_fix else None,
            "confidence": merged_confidence,
            "is_uncertain": merged_uncertain,
            "source_type": merged_source_type,
            "rule_id": rule_id,
            "provenance": merged_provenance,
            "rule_version": primary.rule_version or secondary.rule_version,
            "model_version": primary.model_version or secondary.model_version,
            "deduplication_key": merged_dedup_key,
            "evidence_hash": merged_hash,
        }
    )


def _are_equivalent_secret_rules(rule_a: str | None, rule_b: str | None) -> bool:
    """Return True when both rules represent hardcoded secret detectors (e.g. SEC001 and GITLEAKS-*)."""
    if not rule_a or not rule_b:
        return False
    secret_prefixes = ("SEC001", "GITLEAKS-")
    return any(rule_a.startswith(p) for p in secret_prefixes) and any(
        rule_b.startswith(p) for p in secret_prefixes
    )


def merge_and_deduplicate_findings(findings: list[BugFinding]) -> list[BugFinding]:
    """Deduplicate identical findings and merge overlapping STATIC + AI findings into COMBINED."""
    merged: list[BugFinding] = []
    for candidate in findings:
        matched_idx: int | None = None
        for idx, existing in enumerate(merged):
            # Check exact deduplication_key match first
            if (
                existing.deduplication_key
                and candidate.deduplication_key
                and existing.deduplication_key == candidate.deduplication_key
            ):
                matched_idx = idx
                break
            # Never merge two distinct static analyzer rules unless both are secret detectors on the same line
            if (
                existing.rule_id
                and candidate.rule_id
                and existing.rule_id != candidate.rule_id
                and not _are_equivalent_secret_rules(existing.rule_id, candidate.rule_id)
            ):
                continue
            tol = 1 if existing.source_type != candidate.source_type else 0
            if _lines_overlap(
                existing.source_reference, candidate.source_reference, tolerance=tol
            ) and _categories_compatible(existing.category, candidate.category):
                matched_idx = idx
                break
        if matched_idx is None:
            merged.append(candidate)
        else:
            merged[matched_idx] = _merge_two_findings(merged[matched_idx], candidate)
    return merged


def filter_and_rank_findings(
    findings: list[BugFinding],
    *,
    min_severity: FindingSeverity = "LOW",
    include_static: bool = True,
    include_ai: bool = True,
) -> list[BugFinding]:
    """Filter findings by `min_severity` / source flags, calculate priority score, and sort deterministically."""
    from app.services.bug_priority_service import BugPriorityService

    priority_svc = BugPriorityService()

    min_rank = SEVERITY_RANK.get(min_severity, 2)
    filtered: list[BugFinding] = []
    for f in findings:
        if SEVERITY_RANK.get(f.severity, 0) < min_rank:
            continue
        if not include_static and f.source_type == "STATIC":
            continue
        if not include_ai and f.source_type == "AI":
            continue

        # Ensure priority_score and evidence_level are calibrated
        has_trace = bool(f.dependency_trace)
        is_reproduced = (getattr(f, "reproduction_status", None) or "").upper() == "REPRODUCED"
        resolved_ev_lvl = getattr(f, "evidence_level", None)
        if not resolved_ev_lvl:
            if is_reproduced:
                resolved_ev_lvl = "PROVEN"
            elif f.source_type == "COMBINED" or (
                f.source_type == "STATIC" and (has_trace or str(f.category).lower() in ("secret", "secrets", "supply_chain", "configuration"))
            ):
                resolved_ev_lvl = "STRONG"
            else:
                resolved_ev_lvl = "SUSPECTED"
            f = f.model_copy(update={"evidence_level": resolved_ev_lvl})

        if f.priority_score is None:
            is_sec = str(f.category).lower() in ("security", "secrets", "secret")
            # Only treat actual sanitizer/guard counterevidence as sanitization; never associated tests (D6).
            has_sanitizer_counter = any(
                tok in c.lower()
                for c in (f.counterevidence or [])
                for tok in ("sanitizer", "typecast", "defensive guard", "try/except")
            )
            p_res = priority_svc.calculate_priority(
                severity=str(f.severity),
                evidence_level=resolved_ev_lvl,
                confidence=str(f.confidence),
                has_callers=has_trace,
                is_security=is_sec,
                is_sanitized=has_sanitizer_counter,
                caller_count=len(f.dependency_trace),
            )
            f = f.model_copy(update={"priority_score": p_res.priority_score})

        filtered.append(f)

    filtered.sort(
        key=lambda f: (
            -SEVERITY_RANK.get(f.severity, 0),
            -(f.priority_score or 0),
            -SOURCE_TYPE_PRIORITY.get(f.source_type, 0),
            -CONFIDENCE_RANK.get(f.confidence, 0),
            f.source_reference.file_path,
            f.source_reference.start_line or 0,
        )
    )
    return filtered


# ---------------------------------------------------------------------------
# Default LLMBugDetectionService (Day 3 Service Adapter)
# ---------------------------------------------------------------------------

from ai.services.bug_detection_engine import BugDetectionEngine

# Maintain backward compatibility with existing tests and routes
LLMBugDetectionService = BugDetectionEngine

redact_secrets_from_text = redact_secrets_in_text
