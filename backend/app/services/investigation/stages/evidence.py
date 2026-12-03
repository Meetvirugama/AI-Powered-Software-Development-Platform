"""Evidence Collector: gathers typed deterministic evidence rows per hypothesis (§7.5, §11.2)."""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any
from uuid import UUID

from app.core.secret_redaction import redact
from app.repositories.investigation_repository import InvestigationRepository
from app.services.investigation.models import StageResult, StageStatus
from app.services.investigation.stages.execution_paths import ExecutionPathService
from scanner.cfg_guards import guard_dominance
from scanner.taint_specs import classify_sanitizer


def _snippet_slice(code: str, start_line: int, end_line: int) -> str | None:
    if not code:
        return None
    lines = code.splitlines()
    lo = max(0, start_line - 3)
    hi = min(len(lines), max(start_line + 3, end_line + 2), lo + 40)
    return redact("\n".join(lines[lo:hi]))[:2000]


class EvidenceCollector:
    """Collects GUARD, SANITIZER, EXECUTION_PATH, DEAD_CODE, EXISTING_TEST, MISSING_CONTEXT rows."""

    async def run(self, ctx: Any, policy: Any) -> StageResult:
        def _collect_sync() -> dict[str, int]:
            from app.models.code_chunk import CodeChunk
            from app.models.repository_file import RepositoryFile
            from indexer.chunker import reconstruct_file_from_chunks
            from sqlalchemy import select

            collected = 0
            guards_found = 0
            sanitizers_found = 0
            ep_count = 0

            with ctx.session_factory() as session:
                inv_repo = InvestigationRepository(session)
                hyps = inv_repo.list_hypotheses(ctx.investigation_id, include_refuted=True)[: policy.max_hypotheses]
                ep_svc = ExecutionPathService(session)
                file_cache: dict[str, str] = {}

                for hyp in hyps:
                    if hyp.file_path not in file_cache:
                        f_rec = session.execute(
                            select(RepositoryFile).where(
                                RepositoryFile.repository_id == ctx.repository_id,
                                RepositoryFile.path == hyp.file_path,
                            )
                        ).scalar_one_or_none()
                        if f_rec is not None:
                            chunks = list(
                                session.scalars(
                                    select(CodeChunk).where(CodeChunk.file_id == f_rec.id).order_by(CodeChunk.start_line)
                                ).all()
                            )
                            file_cache[hyp.file_path] = reconstruct_file_from_chunks(chunks) if chunks else ""
                        else:
                            file_cache[hyp.file_path] = ""

                    code = file_cache[hyp.file_path]
                    snippet = _snippet_slice(code, hyp.start_line, hyp.end_line)

                    # 1. Execution path reachability & associated tests
                    path_res = ep_svc._slice_sync(
                        session,
                        repository_id=ctx.repository_id,
                        target_file_path=hyp.file_path,
                        target_symbol_id=None,
                        target_line=hyp.start_line,
                        max_depth=policy.max_depth,
                        min_conf=0.3,
                        max_nodes=40,
                    )
                    nodes_payload = [
                        {
                            "symbol_id": n.symbol_id,
                            "name": n.name,
                            "file_path": n.file_path,
                            "line": n.start_line,
                            "kind": n.kind,
                        }
                        for n in (path_res.backward_nodes + path_res.forward_nodes)[:25]
                    ]
                    edges_payload = [
                        {
                            "from": e.source_id,
                            "to": e.target_id,
                            "edge_type": e.edge_type,
                            "confidence": e.confidence,
                            "resolution_status": e.resolution_status,
                        }
                        for e in path_res.edges[:40]
                    ]
                    inv_repo.upsert_evidence(
                        hypothesis_id=hyp.id,
                        kind="EXECUTION_PATH",
                        polarity="SUPPORTS" if path_res.entry_point else "NEUTRAL",
                        decisive=False,
                        deterministic=True,
                        static_approximation=True,
                        weight=0.8 * path_res.completeness if path_res.entry_point else 0.0,
                        file_path=hyp.file_path,
                        start_line=hyp.start_line,
                        end_line=hyp.end_line,
                        revision=ctx.head_revision,
                        snippet=snippet,
                        producer="ExecutionPathService",
                        payload={
                            "nodes": nodes_payload,
                            "edges": edges_payload,
                            "entry_point": path_res.entry_point,
                            "completeness": path_res.completeness,
                            "truncated": len(path_res.edges) > 40,
                        },
                        dedup_key="exec-path",
                    )
                    ep_count += 1
                    collected += 1

                    if path_res.is_dead_code:
                        inv_repo.upsert_evidence(
                            hypothesis_id=hyp.id,
                            kind="DEAD_CODE",
                            polarity="CONTRADICTS",
                            decisive=False,
                            deterministic=True,
                            static_approximation=True,
                            weight=-0.8,
                            file_path=hyp.file_path,
                            start_line=hyp.start_line,
                            end_line=hyp.end_line,
                            revision=ctx.head_revision,
                            snippet=None,
                            producer="ExecutionPathService",
                            payload={"reason": "No callers or entry points reach symbol"},
                            dedup_key="dead-code",
                        )
                        collected += 1

                    for t_item in path_res.associated_tests[:5]:
                        tkey = hashlib.sha256(
                            f"{t_item.get('test_file_path')}:{t_item.get('test_symbol_name')}".encode()
                        ).hexdigest()[:16]
                        inv_repo.upsert_evidence(
                            hypothesis_id=hyp.id,
                            kind="EXISTING_TEST",
                            polarity="NEUTRAL",
                            decisive=False,
                            deterministic=True,
                            static_approximation=True,
                            weight=0.0,
                            file_path=t_item.get("test_file_path"),
                            start_line=t_item.get("test_start_line"),
                            end_line=t_item.get("test_end_line"),
                            revision=ctx.head_revision,
                            snippet=redact(str(t_item.get("test_snippet") or ""))[:500],
                            producer="ExecutionPathService",
                            payload={
                                "test_file": t_item.get("test_file_path"),
                                "test_name": t_item.get("test_symbol_name"),
                                "association": t_item.get("association_kind", "file_mapping"),
                            },
                            dedup_key=f"test-{tkey}",
                        )
                        collected += 1

                    # 2. CFG Guard dominance (Python files with source text)
                    if code.strip() and hyp.file_path.endswith(".py"):
                        g_res = guard_dominance(
                            code,
                            target_line=hyp.start_line,
                            variable=None,
                            category=hyp.category,
                        )
                        if g_res.dominance in ("ALL_PATHS", "SOME_PATHS"):
                            guards_found += 1
                            inv_repo.upsert_evidence(
                                hypothesis_id=hyp.id,
                                kind="GUARD",
                                polarity="CONTRADICTS" if g_res.dominance == "ALL_PATHS" else "NEUTRAL",
                                decisive=(g_res.dominance == "ALL_PATHS"),
                                deterministic=True,
                                static_approximation=True,
                                weight=-0.4 if g_res.dominance == "SOME_PATHS" else -2.0,
                                file_path=hyp.file_path,
                                start_line=g_res.guard_line or hyp.start_line,
                                end_line=g_res.guard_line or hyp.end_line,
                                revision=ctx.head_revision,
                                snippet=g_res.expression,
                                producer="CFGGuardDominance",
                                payload={
                                    "expression": g_res.expression,
                                    "guarded_variable": g_res.guarded_variable,
                                    "dominance": g_res.dominance,
                                    "guard_line": g_res.guard_line,
                                },
                                dedup_key=f"guard-{g_res.guard_line}-{g_res.dominance}",
                            )
                            collected += 1

                    # 3. Sanitizer classification check from matching raw candidate metadata
                    for rc in ctx.raw_candidates:
                        r_fp = rc.get("fingerprint")
                        if r_fp and r_fp == hyp.fingerprint:
                            for san in rc.get("sanitizers_found") or []:
                                s_name = san.get("name") if isinstance(san, dict) else str(san)
                                s_line = san.get("line") if isinstance(san, dict) else hyp.start_line
                                s_cls, neutralizes = classify_sanitizer(s_name, hyp.rule_family)
                                sanitizers_found += 1
                                inv_repo.upsert_evidence(
                                    hypothesis_id=hyp.id,
                                    kind="SANITIZER",
                                    polarity="CONTRADICTS" if neutralizes else "NEUTRAL",
                                    decisive=bool(neutralizes),
                                    deterministic=True,
                                    static_approximation=True,
                                    weight=-2.0 if neutralizes else 0.0,
                                    file_path=hyp.file_path,
                                    start_line=s_line,
                                    end_line=s_line,
                                    revision=ctx.head_revision,
                                    snippet=s_name,
                                    producer="TaintSpecs",
                                    payload={
                                        "name": s_name,
                                        "class": s_cls or "unknown",
                                        "applies_to_var": None,
                                        "line": s_line,
                                    },
                                    dedup_key=f"san-{s_name}-{s_line}",
                                )
                                collected += 1

                    if path_res.completeness < 0.7 or not code.strip():
                        inv_repo.upsert_evidence(
                            hypothesis_id=hyp.id,
                            kind="MISSING_CONTEXT",
                            polarity="NEUTRAL",
                            decisive=False,
                            deterministic=True,
                            static_approximation=True,
                            weight=0.0,
                            file_path=hyp.file_path,
                            start_line=hyp.start_line,
                            end_line=hyp.end_line,
                            revision=ctx.head_revision,
                            snippet=None,
                            producer="EvidenceCollector",
                            payload={
                                "symbol": hyp.symbol_qualname or hyp.file_path,
                                "reason": "unindexed" if not code.strip() else "unresolved_edge",
                            },
                            dedup_key="missing-ctx",
                        )
                        collected += 1

            return {
                "evidence_collected": collected,
                "guards_found": guards_found,
                "sanitizers_found": sanitizers_found,
                "paths_recorded": ep_count,
            }

        metrics = await asyncio.to_thread(_collect_sync)
        return StageResult(status=StageStatus.SUCCEEDED, output=metrics, metrics=metrics)
