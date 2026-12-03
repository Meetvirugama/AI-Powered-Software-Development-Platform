"""Per-function taint summaries for bounded interprocedural composition (Phase 2)."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field

from scanner.taint_analyzer import TaintAnalyzer, TaintFlowCandidate, TaintNode


@dataclass
class FunctionSummary:
    """Summarizes which parameters of a Python function reach sinks or return values."""

    file_path: str
    name: str
    qualname: str
    start_line: int
    end_line: int
    params: list[str] = field(default_factory=list)
    param_to_sinks: dict[str, list[TaintFlowCandidate]] = field(default_factory=dict)
    tainted_return_params: set[str] = field(default_factory=set)

    @property
    def is_sink_wrapper(self) -> bool:
        return any(not c.is_sanitized for flows in self.param_to_sinks.values() for c in flows)


def summarize_function(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    lines: list[str],
    *,
    file_path: str = "",
    qualname: str | None = None,
    analyzer: TaintAnalyzer | None = None,
) -> FunctionSummary:
    """Compute parameter-to-sink and parameter-to-return summary for one Python function."""
    ta = analyzer or TaintAnalyzer()
    all_args = [
        *getattr(fn_node.args, "posonlyargs", []),
        *fn_node.args.args,
        *fn_node.args.kwonlyargs,
    ]
    params = [a.arg for a in all_args if a.arg not in ("self", "cls")]

    flows = ta.analyze_function(fn_node, lines, file_path=file_path, params_as_sources=True)
    param_to_sinks: dict[str, list[TaintFlowCandidate]] = {}
    for flow in flows:
        if flow.source.name.startswith("param:"):
            pname = flow.source.name.split(":", 1)[1]
            param_to_sinks.setdefault(pname, []).append(flow)

    # Lightweight parameter-to-return propagation trace
    tainted_ret: set[str] = set()
    aliases: dict[str, set[str]] = {p: {p} for p in params}
    for sub in sorted(ast.walk(fn_node), key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0))):
        if isinstance(sub, ast.Assign) and sub.value is not None:
            src_params = {
                p
                for name in ast.walk(sub.value)
                if isinstance(name, ast.Name)
                for p in aliases.get(name.id, set())
            }
            for tgt in sub.targets:
                if isinstance(tgt, ast.Name):
                    aliases[tgt.id] = src_params
        elif isinstance(sub, ast.Return) and sub.value is not None:
            for name in ast.walk(sub.value):
                if isinstance(name, ast.Name):
                    tainted_ret.update(aliases.get(name.id, set()))

    return FunctionSummary(
        file_path=file_path,
        name=fn_node.name,
        qualname=qualname or fn_node.name,
        start_line=fn_node.lineno,
        end_line=getattr(fn_node, "end_lineno", fn_node.lineno),
        params=params,
        param_to_sinks=param_to_sinks,
        tainted_return_params=tainted_ret,
    )


def summarize_file(
    code: str,
    file_path: str = "",
    *,
    analyzer: TaintAnalyzer | None = None,
) -> dict[str, FunctionSummary]:
    """Summarize all top-level functions and class methods in a Python source file."""
    if not code or not code.strip():
        return {}
    try:
        tree = ast.parse(code, filename=file_path or "<module>")
    except SyntaxError:
        return {}

    ta = analyzer or TaintAnalyzer()
    lines = code.splitlines()
    summaries: dict[str, FunctionSummary] = {}

    def _visit(node: ast.AST, prefix: str = "") -> None:
        for child in getattr(node, "body", []):
            if isinstance(child, ast.ClassDef):
                _visit(child, prefix=f"{prefix}{child.name}.")
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qn = f"{prefix}{child.name}"
                summaries[qn] = summarize_function(
                    child,
                    lines,
                    file_path=file_path,
                    qualname=qn,
                    analyzer=ta,
                )

    _visit(tree)
    return summaries


def compose_call_with_summary(
    caller_tainted_args: dict[int, TaintNode],
    callee_summary: FunctionSummary,
) -> list[TaintFlowCandidate]:
    """Compose tainted caller arguments into unsanitized sinks inside `callee_summary`."""
    composed: list[TaintFlowCandidate] = []
    for arg_idx, src_node in caller_tainted_args.items():
        if arg_idx < 0 or arg_idx >= len(callee_summary.params):
            continue
        pname = callee_summary.params[arg_idx]
        for sink_flow in callee_summary.param_to_sinks.get(pname, []):
            if sink_flow.is_sanitized:
                continue
            composed.append(
                TaintFlowCandidate(
                    candidate_id=f"{sink_flow.candidate_id}-interproc",
                    rule_id=sink_flow.rule_id,
                    category=sink_flow.category,
                    vulnerability_type=sink_flow.vulnerability_type,
                    severity=sink_flow.severity,
                    file_path=sink_flow.file_path,
                    start_line=src_node.line,
                    end_line=sink_flow.end_line,
                    source=src_node,
                    sink=sink_flow.sink,
                    propagators=[*sink_flow.propagators],
                    sanitizers_found=[],
                    is_sanitized=False,
                    evidence=(
                        f"Interprocedural flow: caller source `{src_node.name}` reaches callee "
                        f"`{callee_summary.qualname}` parameter `{pname}` -> {sink_flow.sink.expression}"
                    ),
                    remediation=sink_flow.remediation,
                    confidence=sink_flow.confidence,
                )
            )
    return composed
