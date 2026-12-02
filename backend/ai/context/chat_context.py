"""Chat context assembly and memory deduplication.
Owner: Meet — W1-12
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Mapping, Sequence
from typing import Any

from ai.retrieval.base import CodeChunk
from .models import AgentContext, ChatMessage, MemoryEntry, RepositoryFile
from .renderers import format_chunk, format_history_message, format_memory, render_inventory_section
from .token_budget import count_tokens, fit_history, fit_items

logger = logging.getLogger(__name__)

# When code chunks are available, conversation history may use at most this share of the budget.
# Without a cap a long conversation consumed the whole budget and no code reached the model.
HISTORY_BUDGET_SHARE = 0.3
# Below this many tokens a compressed chunk is not worth including.
_MIN_COMPRESSED_CHUNK_TOKENS = 120


def _deduplicate_context_chunks(chunks: Sequence[Any]) -> list[Any]:
    """Deduplicate context chunks sharing identical (file_path, start_line, end_line, content)."""
    unique: list[Any] = []
    seen: set[tuple[str, int, int, str]] = set()
    for ch in chunks:
        if isinstance(ch, str):
            text = ch.strip()
            if not text:
                continue
            key = ("__str__", 0, 0, text)
            if key in seen:
                continue
            seen.add(key)
            unique.append(ch)
            continue
        content = getattr(ch, "content", None)
        if not isinstance(content, str) or not content.strip():
            continue
        fp = str(getattr(ch, "file_path", "") or "").replace("\\", "/").strip()
        start_l = int(getattr(ch, "start_line", 1) or 1)
        end_l = int(getattr(ch, "end_line", start_l) or start_l)
        key = (fp, start_l, end_l, content.strip())
        if key in seen:
            continue
        seen.add(key)
        unique.append(ch)
    return unique


def compress_chunk(chunk: Any, budget: int, *, encoding_name: str = "cl100k_base") -> Any | None:
    """Return a copy of ``chunk`` trimmed to whole leading lines that fit in ``budget`` tokens.

    Line numbers are adjusted so citations to the trimmed chunk stay accurate. Returns None
    when the chunk cannot be copied or not even a useful head fits.
    """
    content = getattr(chunk, "content", None)
    start_line = getattr(chunk, "start_line", None)
    if not isinstance(content, str) or not isinstance(start_line, int) or budget < _MIN_COMPRESSED_CHUNK_TOKENS:
        return None
    lines = content.splitlines()
    kept: list[str] = []
    header_budget = count_tokens(format_chunk(chunk).split("\n", 1)[0], encoding_name=encoding_name) + 16
    used = header_budget
    for line in lines:
        cost = count_tokens(line, encoding_name=encoding_name) + 1
        if used + cost > budget:
            break
        kept.append(line)
        used += cost
    if len(kept) < 3 or len(kept) >= len(lines):
        return None
    note = f"... [{len(lines) - len(kept)} more lines omitted to fit the context budget]"
    try:
        return dataclasses.replace(
            chunk,
            content="\n".join(kept + [note]),
            end_line=start_line + len(kept) - 1,
        )
    except (TypeError, ValueError):
        return None


def dedup_memory(entries: Sequence[MemoryEntry]) -> list[MemoryEntry]:
    """
    De-duplicate memory entries by id and sort by created_at descending.

    Last-write wins: later entries with duplicate ID supersede earlier ones.
    Safe against non-string IDs and missing timestamps.
    """
    seen: dict[str, MemoryEntry] = {}
    for entry in entries:
        if getattr(entry, "status", "active") in ("stale", "archived"):
            continue
        seen[str(entry.id)] = entry

    # Sort by ISO 8601 created_at string descending (newest first)
    return sorted(seen.values(), key=lambda e: str(e.created_at or ""), reverse=True)


def _norm_rel_path(path: Any) -> str:
    raw = str(path or "").replace("\\", "/").strip()
    while raw.startswith("./"):
        raw = raw[2:]
    return raw.lstrip("/")


def fit_inventory_files(
    related_files: Sequence[RepositoryFile],
    chunks_kept: Sequence[Any],
    *,
    max_inventory_tokens: int | None,
    encoding_name: str = "cl100k_base",
) -> tuple[list[RepositoryFile], int | None, int | None, int]:
    """Select displayable inventory entries within *max_inventory_tokens*, prioritizing retained code paths.

    Returns:
        (kept_files, total_related_files_count, total_related_lines, inventory_tokens)
    """
    all_files = list(related_files or [])
    if not all_files:
        return [], None, None, 0

    total_count = len(all_files)
    total_lines = sum(int(getattr(f, "line_count", 0) or 0) for f in all_files)

    kept_chunk_paths = {
        _norm_rel_path(getattr(ch, "file_path", None))
        for ch in chunks_kept
        if not isinstance(ch, str) and getattr(ch, "file_path", None)
    }
    in_code = [f for f in all_files if _norm_rel_path(getattr(f, "path", None)) in kept_chunk_paths]
    others = [f for f in all_files if _norm_rel_path(getattr(f, "path", None)) not in kept_chunk_paths]
    ordered = in_code + others

    def _measure(subset: list[RepositoryFile], *, include_summary_when_empty: bool = True) -> int:
        probe = AgentContext(
            code_chunks=list(chunks_kept),
            related_files=subset,
            total_related_files_count=total_count if (subset or include_summary_when_empty) else None,
            total_related_lines=total_lines if (subset or include_summary_when_empty) else None,
        )
        rendered = render_inventory_section(probe)
        return count_tokens(rendered, encoding_name=encoding_name) if rendered else 0

    if max_inventory_tokens is None:
        capped = ordered[:100]
        inv_tokens = _measure(capped)
        return (
            capped,
            total_count if total_count > len(capped) else None,
            total_lines if total_count > len(capped) else None,
            inv_tokens,
        )

    if max_inventory_tokens <= 0:
        return [], None, None, 0

    candidate_limit = min(100, total_count)
    # Binary search largest prefix of `ordered[:candidate_limit]` whose rendered section fits
    low = 0
    high = candidate_limit
    best_k = -1
    best_tokens = 0
    while low <= high:
        mid = (low + high) // 2
        toks = _measure(ordered[:mid], include_summary_when_empty=True)
        if toks <= max_inventory_tokens:
            best_k = mid
            best_tokens = toks
            low = mid + 1
        else:
            high = mid - 1

    if best_k < 0:
        return [], None, None, 0

    kept_subset = ordered[:best_k]
    return (
        kept_subset,
        total_count,
        total_lines,
        best_tokens,
    )


def build_chat_context(
    max_tokens: int,
    overhead_tokens: int,
    chunks: Sequence[CodeChunk] | None = None,
    memory: Sequence[MemoryEntry] | None = None,
    history: Sequence[ChatMessage | Mapping[str, Any] | Any] | None = None,
    related_files: Sequence[RepositoryFile] | None = None,
    *,
    encoding_name: str = "cl100k_base",
    reserved_output_tokens: int = 0,
    max_inventory_tokens: int | None = None,
) -> AgentContext:
    """
    Assemble token-bounded AgentContext for repository chat.

    Steps:
        1. Normalize and deduplicate memory entries and code chunks.
        2. Sort memory by created_at desc (most recent first).
        3. Cap conversation history & memory so high-priority code chunks are not starved.
        4. Fit code chunks (with leading-line compression fallback) and compute explicit budget telemetry.
    """
    safe_chunks = _deduplicate_context_chunks(chunks) if chunks is not None else []
    safe_memory = list(memory) if memory is not None else []
    safe_files = list(related_files) if related_files is not None else []
    safe_history = [ChatMessage.from_any(m) for m in (history or [])]

    # ---- Step 1 & 2: De-duplicate + sort memory -------------------------
    deduped_memory = dedup_memory(safe_memory)

    # ---- Step 3 & 4: Token-budget-aware truncation ----------------------
    effective_overhead = min(overhead_tokens, max_tokens)
    available_budget = max(0, max_tokens - effective_overhead)

    history_budget = available_budget
    if safe_chunks:
        history_budget = int(available_budget * HISTORY_BUDGET_SHARE)
    history_tokens, history_kept = fit_history(
        safe_history,
        history_budget,
        format_history_message,
        encoding_name=encoding_name,
    )
    remaining_budget = max(0, available_budget - history_tokens)

    # Guard memory against crowding out all code evidence when code chunks exist
    memory_budget = remaining_budget
    if safe_chunks and available_budget >= 400:
        min_code_floor = max(200, int(available_budget * 0.4))
        memory_budget = max(0, remaining_budget - min_code_floor)
    memory_tokens, memory_kept = fit_items(
        deduped_memory,
        memory_budget,
        format_memory,
        encoding_name=encoding_name,
    )
    remaining_budget = max(0, remaining_budget - memory_tokens)

    chunk_tokens, chunks_kept = fit_items(
        safe_chunks,
        remaining_budget,
        format_chunk,
        encoding_name=encoding_name,
    )
    remaining_budget = max(0, remaining_budget - chunk_tokens)

    # Context compression: ensure top-ranked relevant chunks are preserved cleanly instead of dropped.
    if safe_chunks and (not chunks_kept or chunks_kept[0] is not safe_chunks[0]):
        candidates = [safe_chunks[0]] if chunks_kept else safe_chunks[:3]
        for candidate in candidates:
            compressed = compress_chunk(candidate, remaining_budget, encoding_name=encoding_name)
            if compressed is not None:
                compressed_tokens = count_tokens(format_chunk(compressed), encoding_name=encoding_name)
                if compressed_tokens <= remaining_budget:
                    chunks_kept = [compressed, *chunks_kept]
                    chunk_tokens += compressed_tokens
                    remaining_budget -= compressed_tokens
                    break

    chunks_dropped = max(0, len(safe_chunks) - len(chunks_kept))
    budget_exhausted = bool(safe_chunks and not chunks_kept)

    if max_inventory_tokens is not None:
        files_kept, total_files_count, total_lines_count, inventory_tokens = fit_inventory_files(
            safe_files,
            chunks_kept,
            max_inventory_tokens=max_inventory_tokens,
            encoding_name=encoding_name,
        )
    else:
        files_kept = safe_files
        total_files_count = None
        total_lines_count = None
        if files_kept:
            probe_ctx = AgentContext(code_chunks=chunks_kept, related_files=files_kept)
            inventory_tokens = count_tokens(render_inventory_section(probe_ctx), encoding_name=encoding_name)
        else:
            inventory_tokens = 0

    # ---- Step 5: Total token count (retained for context accounting compatibility) ----
    total = (
        effective_overhead
        + history_tokens
        + memory_tokens
        + chunk_tokens
    )

    ctx = AgentContext(
        code_chunks=chunks_kept,
        memory_chunks=memory_kept,
        related_files=files_kept,
        recent_history=history_kept,
        total_tokens=total,
        chunk_tokens=chunk_tokens,
        memory_tokens=memory_tokens,
        history_tokens=history_tokens,
        inventory_tokens=inventory_tokens,
        overhead_tokens=effective_overhead,
        budget_tokens=max_tokens,
        reserved_output_tokens=max(0, int(reserved_output_tokens)),
        chunks_dropped_for_budget=chunks_dropped,
        budget_exhausted=budget_exhausted,
        total_related_files_count=total_files_count,
        total_related_lines=total_lines_count,
    )

    if budget_exhausted:
        logger.warning(
            "context_budget_exhausted",
            extra={
                "total_tokens": total,
                "max_tokens": max_tokens,
                "reserved_output_tokens": reserved_output_tokens,
                "chunks_in": len(safe_chunks),
                "history_tokens": history_tokens,
                "memory_tokens": memory_tokens,
            },
        )
    else:
        logger.debug(
            "context_built",
            extra={
                "total_tokens": total,
                "max_tokens": max_tokens,
                "reserved_output_tokens": reserved_output_tokens,
                "chunks_in": len(safe_chunks),
                "chunks_kept": len(chunks_kept),
                "chunks_dropped": chunks_dropped,
                "memory_in": len(safe_memory),
                "memory_kept": len(memory_kept),
                "history_messages": len(history_kept),
                "related_files": len(safe_files),
            },
        )

    return ctx

