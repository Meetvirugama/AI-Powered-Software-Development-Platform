"""Lightweight intraprocedural Python AST control-flow guard dominance checker."""

from __future__ import annotations

import ast
from dataclasses import dataclass

_EARLY_EXIT_NODES = (ast.Return, ast.Raise, ast.Continue, ast.Break)


@dataclass(frozen=True)
class GuardDominanceResult:
    """Dominance classification of a defensive guard relative to a target line."""

    dominance: str  # ALL_PATHS | SOME_PATHS | NONE
    expression: str | None = None
    guarded_variable: str | None = None
    guard_line: int | None = None


def _is_early_exit_body(stmts: list[ast.stmt]) -> bool:
    return bool(stmts) and any(isinstance(s, _EARLY_EXIT_NODES) for s in stmts)


def _node_span(node: ast.AST) -> tuple[int, int]:
    s = int(getattr(node, "lineno", 0) or 0)
    e = int(getattr(node, "end_lineno", s) or s)
    return s, e


def _contains_line(node: ast.AST, line: int) -> bool:
    s, e = _node_span(node)
    return s <= line <= e


def _extract_guard_kind(
    test: ast.expr,
    *,
    category: str,
    variable: str | None,
) -> tuple[str | None, str | None]:
    """Return `(guard_polarity, var_name)` where guard_polarity is 'null_exit', 'safe_branch', 'bounds_exit', or None."""
    cat = (category or "").lower()
    src_dump = ast.dump(test)

    def _var_match(name: str | None) -> bool:
        return variable is None or name is None or name == variable

    # `x is None` / `x == None` -> safe if body exits; dangerous if target is inside body
    if isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1:
        op = test.ops[0]
        comp = test.comparators[0]
        left_name = test.left.id if isinstance(test.left, ast.Name) else None
        if isinstance(comp, ast.Constant) and comp.value is None and _var_match(left_name):
            if isinstance(op, (ast.Is, ast.Eq)):
                return "null_exit", left_name
            if isinstance(op, (ast.IsNot, ast.NotEq)):
                return "safe_branch", left_name
        # bounds checks (`idx >= len(seq)` exit or `idx < len(seq)` safe branch)
        if "off_by_one" in cat or "boundary" in cat or "len(" in src_dump or isinstance(op, (ast.Lt, ast.GtE)):
            if isinstance(op, ast.GtE):
                return "bounds_exit", left_name
            if isinstance(op, ast.Lt):
                return "safe_branch", left_name

    # `not x` -> early-exit guard for null / boundary / truthiness
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        var_name = test.operand.id if isinstance(test.operand, ast.Name) else None
        if _var_match(var_name):
            return "null_exit", var_name

    # `isinstance(x, ...)` or bare `if x:` -> safe inside positive branch
    if isinstance(test, ast.Call) and isinstance(test.func, ast.Name) and test.func.id == "isinstance":
        arg0 = test.args[0].id if test.args and isinstance(test.args[0], ast.Name) else None
        if _var_match(arg0):
            return "safe_branch", arg0
    if isinstance(test, ast.Name) and _var_match(test.id) and ("null" in cat or "none" in cat or not cat):
        return "safe_branch", test.id

    return None, None


def _line_snippet(lines: list[str], lineno: int) -> str:
    if 1 <= lineno <= len(lines):
        return lines[lineno - 1].strip()[:120]
    return ""


def _walk_block_for_guards(
    stmts: list[ast.stmt],
    *,
    target_line: int,
    lines: list[str],
    category: str,
    variable: str | None,
    in_conditional_path: bool,
) -> GuardDominanceResult | None:
    best_partial: GuardDominanceResult | None = None

    for stmt in stmts:
        s_ln, e_ln = _node_span(stmt)
        if s_ln > target_line:
            break

        # 1. `assert x is not None` dominating subsequent lines on straight-line path
        if isinstance(stmt, ast.Assert) and s_ln < target_line and not in_conditional_path:
            polarity, var_name = _extract_guard_kind(stmt.test, category=category, variable=variable)
            if polarity == "safe_branch":
                return GuardDominanceResult(
                    dominance="ALL_PATHS",
                    expression=_line_snippet(lines, s_ln),
                    guarded_variable=var_name,
                    guard_line=s_ln,
                )

        # 2. `try: <target_line> except ...` handles exception defects on all paths inside `try`
        if isinstance(stmt, ast.Try) and ("exception" in category.lower() or "unhandled" in category.lower()):
            if any(_contains_line(b, target_line) for b in stmt.body) and stmt.handlers:
                return GuardDominanceResult(
                    dominance="ALL_PATHS",
                    expression=_line_snippet(lines, s_ln),
                    guarded_variable=variable,
                    guard_line=s_ln,
                )

        if isinstance(stmt, ast.If):
            polarity, var_name = _extract_guard_kind(stmt.test, category=category, variable=variable)
            target_in_then = any(_contains_line(b, target_line) for b in stmt.body)
            target_in_else = any(_contains_line(b, target_line) for b in stmt.orelse)

            if target_in_then:
                if polarity == "safe_branch":
                    return GuardDominanceResult(
                        dominance="ALL_PATHS",
                        expression=_line_snippet(lines, s_ln),
                        guarded_variable=var_name,
                        guard_line=s_ln,
                    )
                if polarity in ("null_exit", "bounds_exit"):
                    # Dereference is INSIDE `if x is None:` -> unprotected on this branch!
                    return GuardDominanceResult(dominance="NONE")
                nested = _walk_block_for_guards(
                    stmt.body,
                    target_line=target_line,
                    lines=lines,
                    category=category,
                    variable=variable,
                    in_conditional_path=True,
                )
                if nested is not None:
                    return nested
            elif target_in_else:
                if polarity in ("null_exit", "bounds_exit"):
                    return GuardDominanceResult(
                        dominance="ALL_PATHS",
                        expression=_line_snippet(lines, s_ln),
                        guarded_variable=var_name,
                        guard_line=s_ln,
                    )
                nested = _walk_block_for_guards(
                    stmt.orelse,
                    target_line=target_line,
                    lines=lines,
                    category=category,
                    variable=variable,
                    in_conditional_path=True,
                )
                if nested is not None:
                    return nested
            elif e_ln < target_line and polarity in ("null_exit", "bounds_exit"):
                if _is_early_exit_body(stmt.body):
                    dom = "SOME_PATHS" if in_conditional_path else "ALL_PATHS"
                    res = GuardDominanceResult(
                        dominance=dom,
                        expression=_line_snippet(lines, s_ln),
                        guarded_variable=var_name,
                        guard_line=s_ln,
                    )
                    if dom == "ALL_PATHS":
                        return res
                    best_partial = best_partial or res
            elif s_ln <= target_line <= e_ln:
                # Target lies elsewhere inside this `if`, inspect child blocks recursively
                for child_block in (stmt.body, stmt.orelse):
                    nested = _walk_block_for_guards(
                        child_block,
                        target_line=target_line,
                        lines=lines,
                        category=category,
                        variable=variable,
                        in_conditional_path=True,
                    )
                    if nested is not None and nested.dominance != "NONE":
                        best_partial = best_partial or nested

            # Check single-branch conditional guards nested one level deep on a preceding `if`
            if e_ln < target_line:
                for child_block in (stmt.body, stmt.orelse):
                    for inner in child_block:
                        if isinstance(inner, ast.If):
                            p2, v2 = _extract_guard_kind(inner.test, category=category, variable=variable)
                            if p2 in ("null_exit", "bounds_exit") and _is_early_exit_body(inner.body):
                                best_partial = best_partial or GuardDominanceResult(
                                    dominance="SOME_PATHS",
                                    expression=_line_snippet(lines, _node_span(inner)[0]),
                                    guarded_variable=v2,
                                    guard_line=_node_span(inner)[0],
                                )

        elif isinstance(stmt, (ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While, ast.Try)):
            for attr in ("body", "orelse", "finalbody"):
                blk = getattr(stmt, attr, None)
                if isinstance(blk, list) and any(_contains_line(b, target_line) for b in blk):
                    nested = _walk_block_for_guards(
                        blk,
                        target_line=target_line,
                        lines=lines,
                        category=category,
                        variable=variable,
                        in_conditional_path=True,
                    )
                    if nested is not None:
                        return nested

    return best_partial


def guard_dominance(
    code: str,
    target_line: int,
    *,
    variable: str | None = None,
    category: str = "null_safety",
) -> GuardDominanceResult:
    """Evaluate whether a guard dominates `target_line` in its enclosing Python function."""
    if not code or target_line < 1:
        return GuardDominanceResult(dominance="NONE")
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return GuardDominanceResult(dominance="NONE")

    lines = code.splitlines()
    enclosing_fn: ast.FunctionDef | ast.AsyncFunctionDef | None = None
    best_span = 10**9
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _contains_line(node, target_line):
            s, e = _node_span(node)
            if (e - s) < best_span:
                best_span = e - s
                enclosing_fn = node

    if enclosing_fn is None:
        res = _walk_block_for_guards(
            tree.body,
            target_line=target_line,
            lines=lines,
            category=category,
            variable=variable,
            in_conditional_path=False,
        )
        return res or GuardDominanceResult(dominance="NONE")

    res = _walk_block_for_guards(
        enclosing_fn.body,
        target_line=target_line,
        lines=lines,
        category=category,
        variable=variable,
        in_conditional_path=False,
    )
    return res or GuardDominanceResult(dominance="NONE")
