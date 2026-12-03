"""Intelligence context assembly for Explain, Bug Detection, Test Generation, and Review.
Owner: Meet — W1-12 / W2 Intelligence Suite
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from .models import (
    ContextLimits,
    ContextStatus,
    IntelligenceContext,
    MissingContextInfo,
    RepositoryFile,
    SymbolContext,
    TargetSnippet,
)
from .token_budget import count_tokens

logger = logging.getLogger(__name__)


def build_intelligence_context(
    target: TargetSnippet,
    related_symbols: Sequence[SymbolContext] | None = None,
    relevant_chunks: Sequence[Any] | None = None,
    repository_files: Sequence[RepositoryFile] | None = None,
    project_rules: Sequence[str] | None = None,
    token_budget: int = 10_000,
    limits: ContextLimits | None = None,
    revision: str | None = None,
) -> IntelligenceContext:
    """
    Build an enriched, token-bounded context for developer intelligence features:
    Code Explanation, Bug Detection, Test Generation, and Code Review.

    Prioritizes:
        1. Target code snippet (exact lines & content)
        2. Callers & enclosing symbols
        3. Retrieved RAG chunks & types
        4. Repository inventory & conventions
    """
    active_limits = limits or ContextLimits(max_tokens=token_budget)
    effective_budget = active_limits.effective_max_tokens

    # Check for missing or empty target
    if not target or not getattr(target, "content", "").strip():
        target_path = getattr(target, "file_path", "unknown") if target else "unknown"
        return IntelligenceContext(
            target=target or TargetSnippet(file_path=target_path, content="", start_line=1, end_line=1),
            related_symbols=[],
            relevant_chunks=[],
            repository_files=[],
            project_rules=[],
            missing_context=[
                MissingContextInfo(
                    file_path=target_path,
                    reason="Target code snippet is missing or empty",
                    suggested_action="Provide a valid target file path and line range",
                )
            ],
            status=ContextStatus.MISSING_TARGET,
            total_tokens=0,
            token_budget=active_limits.max_tokens,
            revision=revision,
        )

    missing_records: list[MissingContextInfo] = []
    status = ContextStatus.COMPLETE

    # Order related symbols and chunks using primary relevance score + bounded secondary PageRank importance_score
    # Stable sort guarantees original order is preserved whenever scores and importance_scores are equal.
    ordered_symbols = sorted(
        list(related_symbols or []),
        key=lambda s: -(
            float(getattr(s, "score", 1.0) or 0.0)
            + 0.15 * min(1.0, max(0.0, float(getattr(s, "importance_score", 0.0) or 0.0)))
        ),
    )
    safe_symbols = ordered_symbols[: active_limits.max_symbols]
    if related_symbols and len(related_symbols) > active_limits.max_symbols:
        dropped_cnt = len(related_symbols) - active_limits.max_symbols
        missing_records.append(
            MissingContextInfo(
                file_path=target.file_path,
                reason=f"{dropped_cnt} related symbols truncated due to symbol count ceiling ({active_limits.max_symbols})",
            )
        )

    ordered_chunks = sorted(
        list(relevant_chunks or []),
        key=lambda c: -(
            float(getattr(c, "score", 0.0) or 0.0)
            + 0.01 * min(1.0, max(0.0, float(getattr(c, "importance_score", 0.0) or 0.0)))
        ),
    )
    safe_chunks = ordered_chunks[: active_limits.max_chunks]
    if relevant_chunks and len(relevant_chunks) > active_limits.max_chunks:
        dropped_cnt = len(relevant_chunks) - active_limits.max_chunks
        missing_records.append(
            MissingContextInfo(
                file_path=target.file_path,
                reason=f"{dropped_cnt} code chunks truncated due to chunk count ceiling ({active_limits.max_chunks})",
            )
        )

    safe_files = list(repository_files or [])[: active_limits.max_files]
    safe_rules = list(project_rules or [])[: active_limits.max_rules]

    # Step 1: Measure target code tokens against effective budget
    target_tokens = count_tokens(target.content)
    if target_tokens > effective_budget:
        status = ContextStatus.OVERSIZED
        missing_records.append(
            MissingContextInfo(
                file_path=target.file_path,
                symbol_name=target.symbol_name,
                reason=f"Target snippet ({target_tokens} tokens) exceeds context budget (effective limit: {effective_budget} tokens)",
                suggested_action="Narrow the selected line range or symbol scope",
            )
        )
        return IntelligenceContext(
            target=target,
            related_symbols=[],
            relevant_chunks=[],
            repository_files=safe_files,
            project_rules=safe_rules,
            missing_context=missing_records,
            status=status,
            total_tokens=target_tokens,
            token_budget=active_limits.max_tokens,
            revision=revision,
        )

    remaining = effective_budget - target_tokens

    # Fit project rules within a bounded share so constraints/policies fit inside total budget
    if safe_rules and remaining > 0:
        rules_budget = min(remaining, max(128, int(effective_budget * 0.15)))
        fitted_rules = []
        for rule in safe_rules:
            rule_text = rule if isinstance(rule, str) else getattr(rule, "content", str(rule))
            rule_line = f"- {rule_text}"
            rule_tokens = count_tokens(rule_line) + 2
            if rule_tokens <= rules_budget and rule_tokens <= remaining:
                fitted_rules.append(rule)
                rules_budget -= rule_tokens
                remaining -= rule_tokens
            else:
                break
        safe_rules = fitted_rules

    # Reserve a bounded allowance for repository file inventory when code evidence also competes
    _files_reserve = min(remaining // 4, 600) if (safe_files and remaining > 0) else 0
    remaining -= _files_reserve

    # Step 2: Fit related symbols & callers within remaining budget
    fitted_symbols: list[SymbolContext] = []
    for sym in safe_symbols:
        tok = count_tokens(sym.content or sym.name)
        if tok <= remaining:
            fitted_symbols.append(sym)
            remaining -= tok
        else:
            missing_records.append(
                MissingContextInfo(
                    file_path=sym.file_path,
                    symbol_name=sym.name,
                    reason=f"Related symbol {sym.kind} '{sym.name}' omitted due to token budget constraint",
                )
            )

    # Step 3: Fit relevant chunks
    fitted_chunks: list[Any] = []
    for chk in safe_chunks:
        tok = count_tokens(getattr(chk, "content", ""))
        if tok <= remaining:
            fitted_chunks.append(chk)
            remaining -= tok
        else:
            missing_records.append(
                MissingContextInfo(
                    file_path=getattr(chk, "file_path", target.file_path),
                    reason="Code chunk omitted due to token budget constraint",
                )
            )

    if missing_records and status == ContextStatus.COMPLETE:
        status = ContextStatus.PARTIAL

    remaining += _files_reserve
    if safe_files:
        fitted_files = []
        files_header_tokens = 6
        files_avail = max(0, remaining - files_header_tokens)
        files_used = 0
        for rf in safe_files:
            rf_text = f"- {rf.path} ({rf.language}, {rf.line_count} lines)"
            rf_tokens = count_tokens(rf_text) + 1
            if rf_tokens <= files_avail:
                fitted_files.append(rf)
                files_avail -= rf_tokens
                files_used += rf_tokens
            else:
                break
        if fitted_files:
            remaining -= files_header_tokens + files_used
        if len(fitted_files) < len(safe_files):
            missing_records.append(
                MissingContextInfo(
                    file_path="repository_files",
                    reason=(
                        f"Truncated repository file list from {len(safe_files)} "
                        f"to {len(fitted_files)} entries due to token budget"
                    ),
                )
            )
            if status == ContextStatus.COMPLETE:
                status = ContextStatus.PARTIAL
        safe_files = fitted_files

    if missing_records:
        fitted_missing = []
        for idx, mc in enumerate(missing_records):
            mc_file = getattr(mc, "file_path", "") or getattr(mc, "category", "")
            mc_reason = getattr(mc, "reason", "")
            mc_action = getattr(mc, "suggested_action", None) or getattr(mc, "details", None)
            mc_text = f"- {mc_file}: {mc_reason}" + (f" ({mc_action})" if mc_action else "")
            mc_tokens = count_tokens(mc_text) + 1
            if mc_tokens <= remaining:
                fitted_missing.append(mc)
                remaining -= mc_tokens
            elif idx < 2 and effective_budget < 500:
                # Preserve truncation diagnostics on tiny unit-test budgets without blowing total_tokens
                fitted_missing.append(mc)
                remaining = 0
            else:
                break
        missing_records = fitted_missing

    total = max(0, effective_budget - remaining)
    return IntelligenceContext(
        target=target,
        related_symbols=fitted_symbols,
        relevant_chunks=fitted_chunks,
        repository_files=safe_files,
        project_rules=safe_rules,
        missing_context=missing_records,
        status=status,
        total_tokens=total,
        token_budget=active_limits.max_tokens,
        revision=revision,
    )


def build_test_intelligence_context(
    target: TargetSnippet,
    callers: Sequence[SymbolContext] | None = None,
    callees: Sequence[SymbolContext] | None = None,
    constructors: Sequence[SymbolContext] | None = None,
    data_types: Sequence[SymbolContext] | None = None,
    fixtures: Sequence[str] | None = None,
    existing_test_files: Sequence[RepositoryFile] | None = None,
    repository_files: Sequence[RepositoryFile] | None = None,
    project_rules: Sequence[str] | None = None,
    token_budget: int = 10_000,
    limits: ContextLimits | None = None,
    revision: str | None = None,
) -> IntelligenceContext:
    """Build enriched test generation context with callers, callees, constructors, data types, and fixtures (task.md §6)."""
    related: list[SymbolContext] = []
    if callers:
        related.extend(callers)
    if callees:
        related.extend(callees)
    if constructors:
        related.extend(constructors)
    if data_types:
        related.extend(data_types)

    rules = list(project_rules or [])
    if fixtures:
        for f in fixtures[:5]:
            rules.append(f"Repository Fixture: {f}")

    combined_files: list[RepositoryFile] = []
    if existing_test_files:
        combined_files.extend(existing_test_files)
    if repository_files:
        for rf in repository_files:
            if rf not in combined_files:
                combined_files.append(rf)

    return build_intelligence_context(
        target=target,
        related_symbols=related,
        repository_files=combined_files,
        project_rules=rules,
        token_budget=token_budget,
        limits=limits,
        revision=revision,
    )


