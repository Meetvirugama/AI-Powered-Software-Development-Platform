"""Cross-run hypothesis fingerprints and canonical rule families (§11.3)."""

from __future__ import annotations

import hashlib
import re
from uuid import UUID

_RULE_FAMILY_ALIASES: tuple[tuple[str, str], ...] = (
    ("SEC001", "secret"),
    ("GITLEAKS", "secret"),
    ("HARDCODED-SECRET", "secret"),
    ("B608", "sql_injection"),
    ("TAINT-SQL", "sql_injection"),
    ("SQLI", "sql_injection"),
    ("SQL-INJ", "sql_injection"),
    ("SQLALCHEMY-EXECUTE-RAW-QUERY", "sql_injection"),
    ("B307", "code_injection"),
    ("TAINT-CODE", "code_injection"),
    ("CODE-INJ", "code_injection"),
    ("B602", "command_injection"),
    ("TAINT-CMD", "command_injection"),
    ("CMD-INJ", "command_injection"),
    ("TAINT-PATH", "path_traversal"),
    ("PATH-TRAV", "path_traversal"),
    ("TAINT-SSRF", "ssrf"),
    ("TAINT-XSS", "xss"),
    ("AST001", "off_by_one"),
    ("AST-BOUND", "off_by_one"),
    ("AST002", "unhandled_exception"),
    ("AST-EXC", "unhandled_exception"),
    ("AST003", "mutable_default"),
    ("AST-ARG", "mutable_default"),
    ("AST004", "resource_leak"),
    ("AST-RES", "resource_leak"),
    ("AST-NULL", "null_safety"),
    ("AST-UNREACH", "unreachable_code"),
    ("AST-SHADOW", "variable_shadowing"),
    ("AST-ASYNC", "async_error"),
    ("AST-SYNTAX", "syntax_error"),
    ("AST-SEC-001", "code_injection"),
    ("CFG-DEBUG", "insecure_config"),
    ("CFG-CORS", "cors_misconfiguration"),
    ("OSV", "vulnerable_dependency"),
)


def rule_family(rule_id: str | None, category: str | None = None) -> str:
    """Map analyzer-specific rule IDs and categories to one shared defect family."""
    upper_rule = str(rule_id or "").strip().upper()
    for prefix, family in _RULE_FAMILY_ALIASES:
        if prefix in upper_rule:
            return family

    norm_cat = re.sub(r"[^a-z0-9_]+", "_", str(category or "").strip().lower()).strip("_")
    if norm_cat in ("secrets", "secret"):
        return "secret"
    if norm_cat:
        return norm_cat
    if upper_rule:
        return re.sub(r"[^a-z0-9_]+", "_", upper_rule.lower()).strip("_") or "general"
    return "general"


def fingerprint(
    repo_id: UUID | str,
    file_path: str,
    symbol_qualname: str | None,
    rule_fam: str,
    anchor_text: str,
) -> str:
    """Stable finding identity across runs when unrelated lines move (§11.3)."""
    norm = re.sub(r"\s+", " ", str(anchor_text or "")).strip()[:300]
    key = f"{repo_id}|{file_path}|{symbol_qualname or '<module>'}|{rule_fam}|{norm}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


def evidence_hash(text: str | None) -> str | None:
    """Compute a normalized SHA-256 hash prefix for evidence text."""
    clean = str(text or "").strip()
    if not clean:
        return None
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()[:32]
