"""Deterministic builtin regex and fast Python AST static rules.

Extracted from `BuiltinStaticBugScanner` so static rules can be invoked uniformly
without redundantly re-running `ASTBugAnalyzer`.
"""

from __future__ import annotations

import ast
import re
from typing import Any

BUILTIN_RULES_VERSION = "1.0.0"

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
            r"(?i)(\b\w*(?:api_?key|secret|password|passwd|private_?key|access_?token|auth_?token)\w*"
            r"[\x22\x27]?\s*[:=]\s*[\x22\x27])([^\x22\x27\s]{8,})([\x22\x27])"
        ),
    ),
)

_PLACEHOLDER_HINTS = re.compile(
    r"(?i)(\[REDACTED\]|<[^>]*>|\.\.\.|x{4,}|example|placeholder|changeme|your[_-]|dummy|fake|mock|"
    r"test|sample|os\.environ|getenv|settings\.|process\.env|\$\{|none|null|true|false)"
)

_SQL_FSTRING_RE = re.compile(r"(?i)f[\x22\x27]\s*(?:SELECT|INSERT|UPDATE|DELETE)\b.*\{")


def redact_builtin_secrets(text: str) -> str:
    """Mask secret literals in snippet text while keeping surrounding context readable."""
    if not text:
        return text
    out = text
    for pat_name, pat in _SECRET_REDACTION_PATTERNS:
        if pat_name == "credential_assignment":
            def _mask_assign(match: re.Match[str]) -> str:
                if _PLACEHOLDER_HINTS.search(match.group(2)):
                    return match.group(0)
                return f"{match.group(1)}[REDACTED]{match.group(3)}"

            out = pat.sub(_mask_assign, out)
        else:
            out = pat.sub("[REDACTED]", out)
    return out


def _make_finding(
    *,
    finding_id: str,
    category: str,
    severity: str,
    title: str,
    description: str,
    file_path: str,
    start_line: int,
    end_line: int,
    evidence: str,
    suggested_fix: str,
    confidence: str,
    is_uncertain: bool,
    rule_id: str,
    revision: str | None = None,
    repository_id: str | None = None,
    symbol_name: str | None = None,
) -> dict[str, Any]:
    return {
        "id": finding_id,
        "category": category,
        "severity": severity,
        "title": title,
        "description": description,
        "source_reference": {
            "repository_id": repository_id,
            "file_path": file_path,
            "start_line": start_line,
            "end_line": end_line,
            "revision": revision,
            "symbol_name": symbol_name,
        },
        "evidence": evidence,
        "suggested_fix": suggested_fix,
        "confidence": confidence,
        "is_uncertain": is_uncertain,
        "source_type": "STATIC",
        "rule_id": rule_id,
        "rule_version": BUILTIN_RULES_VERSION,
    }


def _scan_python_ast_checks(
    tree: ast.AST,
    *,
    lines: list[str],
    file_path: str,
    base_start_line: int,
    revision: str | None,
    repository_id: str | None,
) -> list[dict[str, Any]]:
    ast_findings: list[dict[str, Any]] = []
    with_open_calls: set[int] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.With):
            for item in node.items:
                if isinstance(item.context_expr, ast.Call):
                    with_open_calls.add(id(item.context_expr))

    def _line_text(lineno: int) -> str:
        idx = lineno - 1
        if 0 <= idx < len(lines):
            return redact_builtin_secrets(lines[idx].strip())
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
                        _make_finding(
                            finding_id=f"static-ast001-{start_ln}",
                            category="off_by_one",
                            severity="HIGH",
                            title="Off-by-one loop upper bound `len(...) + 1`",
                            description=(
                                "Loop iterates up to `len(...) + 1`, which includes index `len(seq)` "
                                "and causes an `IndexError` when indexing a 0-indexed sequence."
                            ),
                            file_path=file_path,
                            start_line=start_ln,
                            end_line=end_ln,
                            revision=revision,
                            repository_id=repository_id,
                            evidence=_line_text(node.lineno),
                            suggested_fix="Use `range(len(seq))` instead of `range(..., len(seq) + 1)`.",
                            confidence="high",
                            is_uncertain=False,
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
                    _make_finding(
                        finding_id=f"static-ast002-{start_ln}",
                        category="unhandled_exception",
                        severity="MEDIUM",
                        title="Swallowed or bare exception handler",
                        description=(
                            "Exception handler catches errors without logging, handling, or re-raising, "
                            "which can mask runtime failures and corrupt program state."
                        ),
                        file_path=file_path,
                        start_line=start_ln,
                        end_line=end_ln,
                        revision=revision,
                        repository_id=repository_id,
                        evidence=_line_text(node.lineno),
                        suggested_fix="Catch specific exception types and log or re-raise the error.",
                        confidence="high",
                        is_uncertain=False,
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
                    _make_finding(
                        finding_id=f"static-ast003-{start_ln}",
                        category="logic_error",
                        severity="MEDIUM",
                        title=f"Mutable default argument in function `{node.name}`",
                        description=(
                            f"Function `{node.name}` uses a mutable literal (`[]`, `{{}}`, or `set()`) "
                            "as a default parameter value, which persists state across calls."
                        ),
                        file_path=file_path,
                        start_line=start_ln,
                        end_line=start_ln,
                        revision=revision,
                        repository_id=repository_id,
                        symbol_name=node.name,
                        evidence=_line_text(node.lineno),
                        suggested_fix=(
                            "Default the parameter to `None` and initialize a new collection inside the function."
                        ),
                        confidence="high",
                        is_uncertain=False,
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
                    _make_finding(
                        finding_id=f"static-b307-{start_ln}",
                        category="security",
                        severity="CRITICAL",
                        title=f"Dangerous use of `{node.func.id}()`",
                        description=(
                            f"Calling `{node.func.id}()` on dynamic input enables arbitrary code execution."
                        ),
                        file_path=file_path,
                        start_line=start_ln,
                        end_line=end_ln,
                        revision=revision,
                        repository_id=repository_id,
                        evidence=_line_text(getattr(node, "lineno", 1)),
                        suggested_fix="Replace `eval()`/`exec()` with `ast.literal_eval()` or safe parsing.",
                        confidence="high",
                        is_uncertain=False,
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
                    _make_finding(
                        finding_id=f"static-b602-{start_ln}",
                        category="security",
                        severity="HIGH",
                        title="Subprocess invocation with `shell=True`",
                        description="Running subprocess commands with `shell=True` exposes command injection risks.",
                        file_path=file_path,
                        start_line=start_ln,
                        end_line=end_ln,
                        revision=revision,
                        repository_id=repository_id,
                        evidence=_line_text(getattr(node, "lineno", 1)),
                        suggested_fix="Pass command arguments as a list with `shell=False`.",
                        confidence="high",
                        is_uncertain=False,
                        rule_id="B602",
                    )
                )
            elif (
                isinstance(node.func, ast.Name)
                and node.func.id == "open"
                and id(node) not in with_open_calls
            ):
                ast_findings.append(
                    _make_finding(
                        finding_id=f"static-ast004-{start_ln}",
                        category="resource_leak",
                        severity="MEDIUM",
                        title="File opened without a `with` context manager",
                        description=(
                            "`open()` is called outside a `with` block; if an exception occurs before "
                            "`.close()`, the file descriptor may leak."
                        ),
                        file_path=file_path,
                        start_line=start_ln,
                        end_line=end_ln,
                        revision=revision,
                        repository_id=repository_id,
                        evidence=_line_text(getattr(node, "lineno", 1)),
                        suggested_fix="Wrap `open(...)` in a `with open(...) as f:` context manager.",
                        confidence="medium",
                        is_uncertain=True,
                        rule_id="AST004",
                    )
                )

    return ast_findings


def scan_builtin_rules(
    *,
    file_path: str,
    code_content: str,
    language: str = "Python",
    base_start_line: int = 1,
    revision: str | None = None,
    repository_id: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Run builtin regex checks (SEC001, B608) and Python AST checks (AST001..AST004, B307, B602)."""
    findings: list[dict[str, Any]] = []
    warnings: list[str] = []

    if not code_content or not code_content.strip():
        return findings, warnings

    lines = code_content.splitlines()

    for offset, raw_line in enumerate(lines):
        line_no = base_start_line + offset
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("//"):
            continue

        for pat_name, pat in _SECRET_REDACTION_PATTERNS:
            m = pat.search(raw_line)
            if not m:
                continue
            matched_val = m.group(2) if pat_name == "credential_assignment" else m.group(0)
            if _PLACEHOLDER_HINTS.search(matched_val) or _PLACEHOLDER_HINTS.search(raw_line):
                continue
            findings.append(
                _make_finding(
                    finding_id=f"static-sec-{line_no}",
                    category="security",
                    severity="CRITICAL",
                    title=f"Hardcoded secret or credential detected ({pat_name})",
                    description=(
                        "A hardcoded credential or secret token appears in source code. "
                        "Credentials committed to source control risk unauthorized access."
                    ),
                    file_path=file_path,
                    start_line=line_no,
                    end_line=line_no,
                    revision=revision,
                    repository_id=repository_id,
                    evidence=redact_builtin_secrets(stripped),
                    suggested_fix="Move the secret to an environment variable or secret manager and rotate the key.",
                    confidence="high",
                    is_uncertain=False,
                    rule_id="SEC001",
                )
            )
            break

        if _SQL_FSTRING_RE.search(raw_line):
            findings.append(
                _make_finding(
                    finding_id=f"static-b608-{line_no}",
                    category="security",
                    severity="HIGH",
                    title="Potential SQL injection via f-string interpolation",
                    description=(
                        "SQL statement is constructed using Python f-string interpolation, "
                        "allowing untrusted values to alter query structure."
                    ),
                    file_path=file_path,
                    start_line=line_no,
                    end_line=line_no,
                    revision=revision,
                    repository_id=repository_id,
                    evidence=redact_builtin_secrets(stripped),
                    suggested_fix="Use parameterized queries with bound parameters (e.g. `:param` or `?`).",
                    confidence="high",
                    is_uncertain=False,
                    rule_id="B608",
                )
            )

    is_python = language.lower() in ("python", "py", "text") or file_path.endswith(".py")
    if is_python and file_path.endswith(".py"):
        try:
            tree = ast.parse(code_content, filename=file_path)
            findings.extend(
                _scan_python_ast_checks(
                    tree,
                    lines=lines,
                    file_path=file_path,
                    base_start_line=base_start_line,
                    revision=revision,
                    repository_id=repository_id,
                )
            )
        except SyntaxError as exc:
            err_line = (base_start_line + (exc.lineno or 1) - 1) if exc.lineno else base_start_line
            warnings.append(f"AST parser error in '{file_path}' at line {err_line}: {exc.msg}.")

    return findings, warnings
