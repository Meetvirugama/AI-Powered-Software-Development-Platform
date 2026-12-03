"""Execution Path Intelligence Service (Phase 2 / §7.3)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import os
import re
from typing import Any
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.database import run_db
from app.models.code_chunk import CodeChunk
from app.models.code_symbol import CodeSymbol
from app.models.repository_file import RepositoryFile
from app.models.symbol_edge import SymbolEdge

_ROUTE_DECORATOR_RE = re.compile(
    r"@(?:\w+\.)?(get|post|put|delete|patch|options|head|api_route|route)\(\s*[\"']([^\"']+)[\"']",
    re.IGNORECASE,
)
_CLI_DECORATOR_RE = re.compile(
    r"@(?:cli|app|click|typer)\.command\(|if\s+__name__\s*==\s*[\"']__main__[\"']",
    re.IGNORECASE,
)
_FRAMEWORK_HANDLER_NAMES = frozenset({"main", "cli", "app"})


@dataclass
class ExecutionPathNode:
    symbol_id: str
    name: str
    kind: str
    file_path: str
    start_line: int
    end_line: int
    signature: str | None = None
    hop_distance: int = 0
    code_snippet: str = ""
    entry_point: dict[str, Any] | None = None


@dataclass
class ExecutionPathEdge:
    source_id: str
    target_id: str
    edge_type: str
    confidence: float
    resolution_status: str


@dataclass
class ExecutionPathResult:
    target_symbol_id: UUID | None
    target_symbol_name: str
    target_file_path: str
    backward_nodes: list[ExecutionPathNode] = field(default_factory=list)
    forward_nodes: list[ExecutionPathNode] = field(default_factory=list)
    edges: list[ExecutionPathEdge] = field(default_factory=list)
    entry_point: dict[str, Any] | None = None
    is_dead_code: bool = False
    associated_tests: list[dict[str, Any]] = field(default_factory=list)
    dependency_trace: list[str] = field(default_factory=list)
    completeness: float = 1.0
    missing_nodes: list[str] = field(default_factory=list)
    static_approximation: bool = True


def detect_entry_point(
    *,
    symbol_name: str,
    file_path: str,
    signature: str | None = None,
    code_snippet: str = "",
) -> dict[str, Any] | None:
    """Detect FastAPI/Flask/Django routes or CLI entry points from signature/code/file context."""
    text_blob = f"{code_snippet}\n{signature or ''}"
    route_match = _ROUTE_DECORATOR_RE.search(text_blob)
    if route_match:
        method = route_match.group(1).upper()
        route = route_match.group(2)
        framework = "fastapi" if "router" in text_blob.lower() or method != "ROUTE" else "flask"
        return {"kind": "http_route", "framework": framework, "method": method, "route": route}

    fp_lower = (file_path or "").lower().replace("\\", "/")
    if fp_lower.endswith(("views.py", "urls.py")) and (
        "request" in (signature or "").lower() or symbol_name.endswith(("_view", "_handler"))
    ):
        return {"kind": "http_route", "framework": "django", "method": "REQUEST", "route": symbol_name}

    if _CLI_DECORATOR_RE.search(text_blob) or (
        symbol_name in _FRAMEWORK_HANDLER_NAMES and ("cli" in fp_lower or "__main__" in fp_lower)
    ):
        return {"kind": "cli", "framework": "cli", "method": "CLI", "route": symbol_name}

    return None


def _is_test_file_path(path: str) -> bool:
    p = (path or "").lower().replace("\\", "/")
    return "test" in p or "spec" in p or p.endswith(("_test.py", ".test.ts", ".spec.ts", ".test.tsx", ".spec.tsx"))


_PG_RECURSIVE_CALLERS_SQL = text(
    """
    WITH RECURSIVE up(symbol_id, depth, path) AS (
        SELECT CAST(:origin AS uuid), 0, ARRAY[CAST(:origin AS uuid)]
      UNION ALL
        SELECT e.source_symbol_id, up.depth + 1, up.path || e.source_symbol_id
        FROM up
        JOIN symbol_edges e
          ON e.target_symbol_id = up.symbol_id
         AND e.repository_id = :repo
         AND e.edge_type = 'calls'
         AND e.resolution_status IN ('resolved', 'ambiguous')
         AND e.confidence >= :min_conf
        WHERE up.depth < :max_depth
          AND e.source_symbol_id IS NOT NULL
          AND NOT e.source_symbol_id = ANY(up.path)
    )
    SELECT DISTINCT ON (symbol_id) symbol_id, depth, path
    FROM up
    WHERE depth > 0
    ORDER BY symbol_id, depth
    LIMIT :max_nodes
    """
)

_PG_RECURSIVE_CALLEES_SQL = text(
    """
    WITH RECURSIVE down(symbol_id, depth, path) AS (
        SELECT CAST(:origin AS uuid), 0, ARRAY[CAST(:origin AS uuid)]
      UNION ALL
        SELECT e.target_symbol_id, down.depth + 1, down.path || e.target_symbol_id
        FROM down
        JOIN symbol_edges e
          ON e.source_symbol_id = down.symbol_id
         AND e.repository_id = :repo
         AND e.edge_type = 'calls'
         AND e.resolution_status IN ('resolved', 'ambiguous')
         AND e.confidence >= :min_conf
        WHERE down.depth < :max_depth
          AND e.target_symbol_id IS NOT NULL
          AND NOT e.target_symbol_id = ANY(down.path)
    )
    SELECT DISTINCT ON (symbol_id) symbol_id, depth, path
    FROM down
    WHERE depth > 0
    ORDER BY symbol_id, depth
    LIMIT :max_nodes
    """
)


class ExecutionPathService:
    """Bounded recursive-CTE / Python-BFS reachability & slice builder executed via `run_db`."""

    def __init__(self, db: Any) -> None:
        self.db = db

    @staticmethod
    def _traverse_sync(
        session: Session,
        *,
        repository_id: UUID,
        origin_id: UUID,
        direction: str,
        max_depth: int,
        min_conf: float,
        max_nodes: int,
    ) -> tuple[list[tuple[UUID, int]], list[ExecutionPathEdge]]:
        dialect_name = getattr(getattr(session.get_bind(), "dialect", None), "name", "sqlite")
        collected_edges: list[ExecutionPathEdge] = []

        if dialect_name == "postgresql":
            sql = _PG_RECURSIVE_CALLERS_SQL if direction == "backward" else _PG_RECURSIVE_CALLEES_SQL
            rows = session.execute(
                sql,
                {
                    "origin": str(origin_id),
                    "repo": str(repository_id),
                    "min_conf": min_conf,
                    "max_depth": max_depth,
                    "max_nodes": max_nodes,
                },
            ).fetchall()
            nodes = [(r[0] if isinstance(r[0], UUID) else UUID(str(r[0])), int(r[1])) for r in rows]
            return nodes, collected_edges

        # SQLite / generic dialect Python BFS fallback (same semantics: resolution_status + confidence filter)
        visited: dict[UUID, int] = {origin_id: 0}
        ordered: list[tuple[UUID, int]] = []
        queue: deque[tuple[UUID, int]] = deque([(origin_id, 0)])

        while queue and len(ordered) < max_nodes:
            curr_id, depth = queue.popleft()
            if depth >= max_depth:
                continue

            if direction == "backward":
                stmt = select(SymbolEdge).where(
                    SymbolEdge.repository_id == repository_id,
                    SymbolEdge.target_symbol_id == curr_id,
                    SymbolEdge.edge_type == "calls",
                    SymbolEdge.resolution_status.in_(("resolved", "ambiguous")),
                    SymbolEdge.confidence >= min_conf,
                )
            else:
                stmt = select(SymbolEdge).where(
                    SymbolEdge.repository_id == repository_id,
                    SymbolEdge.source_symbol_id == curr_id,
                    SymbolEdge.edge_type == "calls",
                    SymbolEdge.resolution_status.in_(("resolved", "ambiguous")),
                    SymbolEdge.confidence >= min_conf,
                )

            edges = list(session.execute(stmt.order_by(SymbolEdge.confidence.desc())).scalars().all())
            for edge in edges:
                next_id = edge.source_symbol_id if direction == "backward" else edge.target_symbol_id
                if next_id is None:
                    continue
                collected_edges.append(
                    ExecutionPathEdge(
                        source_id=str(edge.source_symbol_id),
                        target_id=str(edge.target_symbol_id),
                        edge_type=str(edge.edge_type),
                        confidence=float(edge.confidence or 1.0),
                        resolution_status=str(edge.resolution_status or "resolved"),
                    )
                )
                if next_id not in visited:
                    visited[next_id] = depth + 1
                    ordered.append((next_id, depth + 1))
                    queue.append((next_id, depth + 1))
                    if len(ordered) >= max_nodes:
                        break

        return ordered, collected_edges

    @staticmethod
    def _build_node_metadata_sync(
        session: Session,
        *,
        repository_id: UUID,
        symbol_depth_pairs: list[tuple[UUID, int]],
    ) -> list[ExecutionPathNode]:
        if not symbol_depth_pairs:
            return []
        sym_ids = [sid for sid, _ in symbol_depth_pairs]
        depth_map = dict(symbol_depth_pairs)

        syms = {
            s.id: s
            for s in session.execute(
                select(CodeSymbol).where(CodeSymbol.id.in_(sym_ids), CodeSymbol.repository_id == repository_id)
            ).scalars().all()
        }
        file_ids = list({s.file_id for s in syms.values()})
        files = {
            f.id: f
            for f in session.execute(select(RepositoryFile).where(RepositoryFile.id.in_(file_ids))).scalars().all()
        } if file_ids else {}

        nodes: list[ExecutionPathNode] = []
        for sid in sym_ids:
            sym = syms.get(sid)
            if sym is None:
                continue
            f_rec = files.get(sym.file_id)
            fpath = f_rec.path if f_rec else "unknown"
            chunk = session.execute(
                select(CodeChunk).where(
                    CodeChunk.file_id == sym.file_id,
                    CodeChunk.start_line <= sym.end_line,
                    CodeChunk.end_line >= sym.start_line,
                ).limit(1)
            ).scalar_one_or_none()
            snippet = ""
            if chunk and chunk.content:
                lines = chunk.content.splitlines()
                rel_s = max(0, sym.start_line - chunk.start_line - 3)
                rel_e = min(len(lines), sym.end_line - chunk.start_line + 1)
                snippet = "\n".join(lines[rel_s:rel_e])[:1200]
            ep = detect_entry_point(
                symbol_name=sym.name,
                file_path=fpath,
                signature=sym.signature,
                code_snippet=snippet,
            )
            nodes.append(
                ExecutionPathNode(
                    symbol_id=str(sym.id),
                    name=sym.name,
                    kind=sym.kind,
                    file_path=fpath,
                    start_line=sym.start_line,
                    end_line=sym.end_line,
                    signature=sym.signature,
                    hop_distance=depth_map.get(sid, 1),
                    code_snippet=snippet,
                    entry_point=ep,
                )
            )
        return nodes

    @staticmethod
    def _find_associated_tests_sync(
        session: Session,
        *,
        repository_id: UUID,
        backward_nodes: list[ExecutionPathNode],
        target_file_path: str,
    ) -> list[dict[str, Any]]:
        tests: list[dict[str, Any]] = []
        for node in backward_nodes:
            if _is_test_file_path(node.file_path):
                tests.append(
                    {
                        "test_file_path": node.file_path,
                        "test_symbol_name": node.name,
                        "test_start_line": node.start_line,
                        "test_end_line": node.end_line,
                        "test_snippet": node.code_snippet,
                        "association_kind": "caller",
                    }
                )
        if not tests and target_file_path:
            stem = os.path.splitext(os.path.basename(target_file_path))[0]
            for cand in (f"test_{stem}.py", f"{stem}_test.py", f"{stem}.test.ts", f"{stem}.spec.ts"):
                f_rec = session.execute(
                    select(RepositoryFile).where(
                        RepositoryFile.repository_id == repository_id,
                        RepositoryFile.path.ilike(f"%{cand}"),
                    ).limit(1)
                ).scalar_one_or_none()
                if f_rec is None:
                    continue
                syms = list(
                    session.execute(
                        select(CodeSymbol).where(
                            CodeSymbol.file_id == f_rec.id,
                            CodeSymbol.repository_id == repository_id,
                        ).limit(3)
                    ).scalars().all()
                )
                for ts in syms:
                    tests.append(
                        {
                            "test_file_path": f_rec.path,
                            "test_symbol_name": ts.name,
                            "test_start_line": ts.start_line,
                            "test_end_line": ts.end_line,
                            "test_snippet": "",
                            "association_kind": "file_mapping",
                        }
                    )
                if not syms:
                    tests.append(
                        {
                            "test_file_path": f_rec.path,
                            "test_symbol_name": f_rec.path,
                            "test_start_line": 1,
                            "test_end_line": 1,
                            "test_snippet": "",
                            "association_kind": "file_mapping",
                        }
                    )
                break
        return tests

    def _slice_sync(
        self,
        session: Session,
        *,
        repository_id: UUID,
        target_file_path: str,
        target_symbol_id: UUID | None,
        target_line: int | None,
        max_depth: int,
        min_conf: float,
        max_nodes: int,
    ) -> ExecutionPathResult:
        target_sym: CodeSymbol | None = None
        if target_symbol_id is not None:
            target_sym = session.execute(
                select(CodeSymbol).where(
                    CodeSymbol.id == target_symbol_id,
                    CodeSymbol.repository_id == repository_id,
                )
            ).scalar_one_or_none()
        elif target_line is not None:
            f_rec = session.execute(
                select(RepositoryFile).where(
                    RepositoryFile.repository_id == repository_id,
                    RepositoryFile.path == target_file_path,
                )
            ).scalar_one_or_none()
            if f_rec is not None:
                target_sym = session.execute(
                    select(CodeSymbol).where(
                        CodeSymbol.file_id == f_rec.id,
                        CodeSymbol.start_line <= target_line,
                        CodeSymbol.end_line >= target_line,
                    ).order_by((CodeSymbol.end_line - CodeSymbol.start_line).asc()).limit(1)
                ).scalar_one_or_none()

        if target_sym is None:
            tests = self._find_associated_tests_sync(
                session,
                repository_id=repository_id,
                backward_nodes=[],
                target_file_path=target_file_path,
            )
            return ExecutionPathResult(
                target_symbol_id=None,
                target_symbol_name="",
                target_file_path=target_file_path,
                associated_tests=tests,
                dependency_trace=[f"{target_file_path}:{target_line or 1}"],
                completeness=0.7,
            )

        back_pairs, back_edges = self._traverse_sync(
            session,
            repository_id=repository_id,
            origin_id=target_sym.id,
            direction="backward",
            max_depth=max_depth,
            min_conf=min_conf,
            max_nodes=max_nodes,
        )
        fwd_pairs, fwd_edges = self._traverse_sync(
            session,
            repository_id=repository_id,
            origin_id=target_sym.id,
            direction="forward",
            max_depth=max_depth,
            min_conf=min_conf,
            max_nodes=max_nodes,
        )

        target_nodes = self._build_node_metadata_sync(
            session, repository_id=repository_id, symbol_depth_pairs=[(target_sym.id, 0)]
        )
        target_node = target_nodes[0] if target_nodes else None
        back_nodes = self._build_node_metadata_sync(
            session, repository_id=repository_id, symbol_depth_pairs=back_pairs
        )
        fwd_nodes = self._build_node_metadata_sync(
            session, repository_id=repository_id, symbol_depth_pairs=fwd_pairs
        )

        non_test_callers = [n for n in back_nodes if not _is_test_file_path(n.file_path)]
        entry_point = (target_node.entry_point if target_node else None) or next(
            (n.entry_point for n in reversed(back_nodes) if n.entry_point is not None),
            None,
        )
        is_dead = entry_point is None and not non_test_callers

        tests = self._find_associated_tests_sync(
            session,
            repository_id=repository_id,
            backward_nodes=back_nodes,
            target_file_path=target_file_path,
        )

        trace = [f"{n.file_path}:{n.start_line} ({n.name})" for n in reversed(back_nodes)]
        trace.append(f"{target_file_path}:{target_sym.start_line} ({target_sym.name})")
        trace.extend(f"{n.file_path}:{n.start_line} ({n.name})" for n in fwd_nodes)

        all_edges = [*back_edges, *fwd_edges]
        if all_edges:
            resolved_cnt = sum(1 for e in all_edges if e.resolution_status == "resolved")
            comp = round(resolved_cnt / len(all_edges), 3)
        elif is_dead:
            comp = 0.8
        else:
            comp = 1.0

        missing = (
            ["No resolved callers or framework entry point reached target symbol"]
            if is_dead
            else []
        )
        return ExecutionPathResult(
            target_symbol_id=target_sym.id,
            target_symbol_name=target_sym.name,
            target_file_path=target_file_path,
            backward_nodes=back_nodes,
            forward_nodes=fwd_nodes,
            edges=all_edges,
            entry_point=entry_point,
            is_dead_code=is_dead,
            associated_tests=tests,
            dependency_trace=trace,
            completeness=comp,
            missing_nodes=missing,
        )

    async def slice_for_symbol(
        self,
        *,
        repository_id: UUID,
        target_file_path: str,
        target_symbol_id: UUID | None = None,
        target_line: int | None = None,
        max_depth: int = 3,
        min_conf: float = 0.3,
        max_nodes: int = 60,
    ) -> ExecutionPathResult:
        """Compute bounded execution path slice using `run_db` (never blocks the asyncio loop)."""
        if self.db is None:
            return ExecutionPathResult(
                target_symbol_id=target_symbol_id,
                target_symbol_name="",
                target_file_path=target_file_path,
                completeness=0.5,
                missing_nodes=["Database session unavailable for execution path traversal"],
            )

        return await run_db(
            self.db,
            self._slice_sync,
            self.db,
            repository_id=repository_id,
            target_file_path=target_file_path,
            target_symbol_id=target_symbol_id,
            target_line=target_line,
            max_depth=max_depth,
            min_conf=min_conf,
            max_nodes=max_nodes,
        )
