"""Checkpoint-driven InvestigationOrchestrator (Phase 3 / §10.3)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import time
from typing import Any
from uuid import UUID

from sqlalchemy.exc import OperationalError

from app.core.secret_redaction import redact
from app.repositories.investigation_repository import InvestigationRepository
from app.services.investigation.context import InvestigationContext
from app.services.investigation.events import InvestigationEventPublisher
from app.services.investigation.fingerprints import fingerprint, rule_family
from app.services.investigation.models import InvestigationCheckpoint, StageResult, StageStatus
from app.services.investigation.policy import STAGE_TIMEOUTS, InvestigationPolicy, resolve_effective_policy
from app.services.investigation.queue import heartbeat, schedule_retry
from app.services.investigation.stages.evidence import EvidenceCollector
from app.services.investigation.stages.execution_paths import ExecutionPathService
from app.services.investigation.stages.hypotheses import HypothesisEngine
from app.services.investigation.stages.recon import run_recon_stage
from app.services.investigation.stages.report import run_report_stage
from app.services.investigation.stages.verification import VerificationEngine, run_verify_static_stage

logger = logging.getLogger(__name__)


class RetryableStageError(RuntimeError):
    """Raised by stages on transient dependency failures eligible for exponential retry."""


@dataclass
class ClaimedJob:
    investigation_id: UUID
    worker_id: str
    lease_seconds: int = 120


StageHandler = Callable[[InvestigationContext, InvestigationPolicy], Awaitable[StageResult]]


async def _run_static_stage(ctx: InvestigationContext, policy: InvestigationPolicy) -> StageResult:
    from app.models.code_chunk import CodeChunk
    from app.services.bug_candidate_discovery import BugCandidateDiscoveryService
    from app.services.bug_detection_orchestrator import BuiltinStaticBugScanner
    from indexer.chunker import reconstruct_file_from_chunks
    from sqlalchemy import select

    files = list((ctx.recon_data or {}).get("files") or [])[:100]
    if not files:
        return StageResult(status=StageStatus.SUCCEEDED, output={"files_scanned": 0, "candidates": 0})

    def _scan_all() -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
        builtin = BuiltinStaticBugScanner()
        discovery = BugCandidateDiscoveryService()
        collected_raw: list[dict[str, Any]] = []
        statuses_out: list[dict[str, Any]] = []

        with ctx.session_factory() as session:
            for f_meta in files:
                file_uuid = UUID(str(f_meta["id"]))
                fpath = str(f_meta["path"])
                lang = str(f_meta.get("language") or "python")
                chunks = list(
                    session.scalars(
                        select(CodeChunk)
                        .where(CodeChunk.file_id == file_uuid)
                        .order_by(CodeChunk.start_line)
                    ).all()
                )
                code = reconstruct_file_from_chunks(chunks) if chunks else ""
                if not code.strip():
                    continue
                b_items, _ = builtin.scan(
                    file_path=fpath,
                    code_content=code,
                    language=lang,
                    base_start_line=1,
                    revision=ctx.head_revision,
                    repository_id=str(ctx.repository_id),
                )
                for bf in b_items:
                    collected_raw.append(bf.model_dump(mode="json"))

                cands, st_list = discovery.discover_candidates_with_status(
                    file_path=fpath,
                    code_content=code,
                    language=lang,
                    scan_mode="standard" if policy.mode != "deep" else "deep",
                    repository_id=ctx.repository_id,
                )
                for cand in cands:
                    collected_raw.append(cand.to_dict())
                if not statuses_out:
                    statuses_out = [s.to_dict() for s in st_list]

            # Persist hypotheses up to policy.max_hypotheses
            inv_repo = InvestigationRepository(session)
            saved_count = 0
            for item in collected_raw[: policy.max_hypotheses]:
                src_ref = item.get("source_reference") or {}
                item.setdefault(
                    "fingerprint",
                    fingerprint(
                        ctx.repository_id,
                        str(src_ref.get("file_path") or item.get("file_path") or "unknown"),
                        src_ref.get("symbol_name"),
                        rule_family(item.get("rule_id"), item.get("category")),
                        str(item.get("evidence") or item.get("title") or ""),
                    ),
                )
                inv_repo.upsert_hypothesis_from_finding(
                    investigation_id=ctx.investigation_id,
                    repository_id=ctx.repository_id,
                    raw=item,
                )
                saved_count += 1
        return collected_raw, statuses_out, saved_count

    raw_cands, st_list, saved_cnt = await asyncio.to_thread(_scan_all)
    ctx.raw_candidates = raw_cands
    ctx.analyzer_statuses = st_list
    return StageResult(
        status=StageStatus.SUCCEEDED,
        output={"files_scanned": len(files), "candidates": saved_cnt, "analyzers": st_list},
        metrics={"candidates": saved_cnt},
    )


async def _run_paths_stage(ctx: InvestigationContext, policy: InvestigationPolicy) -> StageResult:
    def _trace_sync() -> list[dict[str, Any]]:
        with ctx.session_factory() as session:
            inv_repo = InvestigationRepository(session)
            hyps = inv_repo.list_hypotheses(ctx.investigation_id, include_refuted=False)[:15]
            ep_svc = ExecutionPathService(session)
            paths_out: list[dict[str, Any]] = []
            for h in hyps:
                res = ep_svc._slice_sync(
                    session,
                    repository_id=ctx.repository_id,
                    target_file_path=h.file_path,
                    target_symbol_id=None,
                    target_line=h.start_line,
                    max_depth=policy.max_depth,
                    min_conf=0.3,
                    max_nodes=40,
                )
                paths_out.append(
                    {
                        "hypothesis_id": str(h.id),
                        "entry_point": res.entry_point,
                        "is_dead_code": res.is_dead_code,
                        "completeness": res.completeness,
                        "trace_len": len(res.dependency_trace),
                    }
                )
            return paths_out

    traces = await asyncio.to_thread(_trace_sync)
    ctx.execution_paths = traces
    return StageResult(
        status=StageStatus.SUCCEEDED,
        output={"paths_traced": len(traces)},
        metrics={"paths_traced": len(traces)},
    )


def default_stage_handlers() -> dict[str, StageHandler]:
    async def _recon(ctx: InvestigationContext, _policy: InvestigationPolicy) -> StageResult:
        return await run_recon_stage(ctx)

    async def _report(ctx: InvestigationContext, _policy: InvestigationPolicy) -> StageResult:
        return await run_report_stage(ctx)

    def _lazy_guard():
        from app.core.config import get_settings
        from app.core.lifespan import build_llm_gateway
        from app.core.redis import get_redis
        from app.services.investigation.llm_policy import LLMBudgetGuard

        settings = get_settings()
        gw = None
        try:
            gw = build_llm_gateway(settings, get_redis())
        except Exception:  # noqa: BLE001 - degrades to None cleanly
            gw = None
        return LLMBudgetGuard(
            gw,
            redis_client=get_redis(),
            rpm_limit=int(getattr(settings, "investigation_llm_rpm", 20)),
        )

    hyp_engine = HypothesisEngine(llm_guard=_lazy_guard())
    ev_collector = EvidenceCollector()

    async def _hypotheses(ctx: InvestigationContext, policy: InvestigationPolicy) -> StageResult:
        return await hyp_engine.run(ctx, policy)

    async def _evidence(ctx: InvestigationContext, policy: InvestigationPolicy) -> StageResult:
        return await ev_collector.run(ctx, policy)

    async def _verify_static(ctx: InvestigationContext, policy: InvestigationPolicy) -> StageResult:
        return await run_verify_static_stage(ctx, policy)

    def _deferred_stage(label: str) -> StageHandler:
        async def _skip(_ctx: InvestigationContext, _policy: InvestigationPolicy) -> StageResult:
            return StageResult(status=StageStatus.SKIPPED, reason=f"{label} deferred to later phase")

        return _skip

    return {
        "recon": _recon,
        "static": _run_static_stage,
        "paths": _run_paths_stage,
        "hypotheses": _hypotheses,
        "evidence": _evidence,
        "verify_static": _verify_static,
        "reproduction": _deferred_stage("ReproductionEngine"),
        "verify_dynamic": _deferred_stage("DynamicVerification"),
        "fix": _deferred_stage("FixProposalService"),
        "differential": _deferred_stage("DifferentialValidation"),
        "report": _report,
    }


class InvestigationOrchestrator:
    """Executes durable multi-stage bug investigations with checkpoint resume & lease checks."""

    def __init__(
        self,
        *,
        session_factory: Any,
        stages: dict[str, StageHandler] | None = None,
        events: InvestigationEventPublisher | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.stages = stages or default_stage_handlers()
        self.events = events or InvestigationEventPublisher()
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _is_lease_owned(self, job: ClaimedJob) -> bool:
        if not job.worker_id:
            return True
        with self.session_factory() as session:
            return heartbeat(session, job.investigation_id, job.worker_id, job.lease_seconds)

    async def run(self, job: ClaimedJob) -> str:
        """Run or resume a claimed investigation until completion, pause, retry, or lease loss."""
        def _load_init() -> tuple[Any, InvestigationCheckpoint, InvestigationPolicy]:
            with self.session_factory() as session:
                inv = InvestigationRepository(session).load(job.investigation_id)
                if inv is None:
                    return None, InvestigationCheckpoint(), resolve_effective_policy(mode="offline")
                ckpt = InvestigationCheckpoint.model_validate(inv.checkpoint or {})
                pol_dict = inv.policy or {}
                pol = resolve_effective_policy(
                    mode=str(inv.mode),
                    options=pol_dict,
                    runner_available=bool(pol_dict.get("reproduction_enabled", False)),
                )
                return inv, ckpt, pol

        inv, ckpt, policy = await asyncio.to_thread(_load_init)
        if inv is None:
            return "MISSING"

        ctx = InvestigationContext.from_model(
            inv,
            policy=policy,
            checkpoint=ckpt,
            session_factory=self.session_factory,
            event_publisher=self.events,
        )
        started_at = inv.started_at or self.clock()
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=timezone.utc)
        deadline = started_at + timedelta(seconds=policy.wall_clock_budget_s)

        for stage_id in policy.stages:
            if stage_id in ckpt.completed_stages:
                continue

            def _check_cancel_and_lease() -> tuple[bool, bool]:
                with self.session_factory() as session:
                    cancelled = InvestigationRepository(session).cancel_requested(inv.id)
                    if cancelled:
                        return True, True
                    owned = heartbeat(session, inv.id, job.worker_id, job.lease_seconds) if job.worker_id else True
                    return False, owned

            cancelled, lease_ok = await asyncio.to_thread(_check_cancel_and_lease)
            if cancelled:
                await asyncio.to_thread(_finalize_sync, self.session_factory, inv.id, status="CANCELLED")
                await self.events.done(inv.id, inv.user_id, "CANCELLED", {})
                return "CANCELLED"
            if not lease_ok:
                logger.warning("investigation_lease_lost_stopping", extra={"investigation_id": str(inv.id)})
                return "LEASE_LOST"

            if self.clock() > deadline:
                await asyncio.to_thread(
                    _mark_and_complete_sync,
                    self.session_factory,
                    inv.id,
                    stage_id,
                    StageStatus.SKIPPED.value,
                    ckpt,
                    reason="wall_clock_budget",
                )
                ckpt.completed_stages.append(stage_id)
                continue

            await asyncio.to_thread(
                _mark_running_sync,
                self.session_factory,
                inv.id,
                stage_id,
                ckpt.iteration,
            )
            await self.events.stage_started(inv.id, inv.user_id, stage_id, ckpt.iteration)

            t0 = time.perf_counter()
            handler = self.stages.get(stage_id)
            timeout_s = float(STAGE_TIMEOUTS.get(stage_id, 120.0))
            stage_reason: str | None = None
            stage_output: dict[str, Any] = {}
            stage_metrics: dict[str, Any] = {}

            try:
                if handler is None:
                    res = StageResult(status=StageStatus.SKIPPED, reason="unregistered_stage")
                else:
                    res = await asyncio.wait_for(handler(ctx, policy), timeout=timeout_s)
                stage_status = res.status.value
                stage_output = dict(res.output or {})
                stage_metrics = dict(res.metrics or {})
                stage_reason = res.reason
            except asyncio.TimeoutError:
                stage_status = StageStatus.TIMED_OUT.value
                stage_reason = f"Stage exceeded {timeout_s:.0f}s timeout"
            except RetryableStageError as retry_exc:
                retry_reason = redact(str(retry_exc))
                next_state = await asyncio.to_thread(
                    _schedule_retry_sync,
                    self.session_factory,
                    inv.id,
                    retry_reason,
                )
                await self.events.status_changed(inv.id, inv.user_id, next_state, reason=retry_reason)
                return next_state
            except Exception as exc:  # noqa: BLE001 - stage failure recorded deterministically
                stage_status = StageStatus.FAILED.value
                stage_reason = redact(str(exc))[:300] or type(exc).__name__
                logger.warning(
                    "investigation_stage_failed",
                    extra={"investigation_id": str(inv.id), "stage": stage_id, "error": stage_reason},
                )

            stage_metrics.setdefault("duration_ms", int((time.perf_counter() - t0) * 1000))

            # Verify lease still held BEFORE writing stage completion (T22)
            still_owned = await asyncio.to_thread(self._is_lease_owned, job)
            if not still_owned:
                logger.warning("investigation_lease_lost_before_commit", extra={"investigation_id": str(inv.id)})
                return "LEASE_LOST"

            ckpt.completed_stages.append(stage_id)
            ckpt.current_stage = stage_id
            ckpt.tokens_used += int(stage_metrics.get("tokens", 0) or 0)

            try:
                await asyncio.to_thread(
                    _complete_stage_sync,
                    self.session_factory,
                    inv.id,
                    stage_id,
                    stage_status,
                    ckpt,
                    output=stage_output,
                    metrics=stage_metrics,
                    reason=stage_reason,
                )
            except OperationalError as db_exc:
                # T21: Transient DB failure during stage completion schedules bounded retry
                db_reason = redact(str(db_exc))
                next_state = await asyncio.to_thread(
                    _schedule_retry_sync,
                    self.session_factory,
                    inv.id,
                    db_reason,
                )
                return next_state

            await self.events.stage_completed(
                inv.id,
                inv.user_id,
                stage_id,
                stage_status,
                iteration=ckpt.iteration,
                duration_ms=stage_metrics.get("duration_ms"),
                reason=stage_reason,
            )

        def _finish_sync() -> tuple[str, dict[str, int]]:
            with self.session_factory() as session:
                repo = InvestigationRepository(session)
                # V-10: transition unfinished hypotheses to INCONCLUSIVE if wall clock ran out
                if self.clock() > deadline:
                    ver = VerificationEngine()
                    for hyp in repo.list_hypotheses(inv.id, include_refuted=True):
                        evs = repo.list_evidence(hyp.id)
                        tr = ver.apply(hyp, evs, budget_exhausted=True)
                        if tr is not None:
                            hyp.state = tr.to_state
                            repo.record_transition(
                                hypothesis_id=hyp.id,
                                from_state=tr.from_state,
                                to_state=tr.to_state,
                                rule_id=tr.rule_id,
                                evidence_ids=tr.evidence_ids,
                                actor=tr.actor,
                            )
                final_status = "COMPLETED_PARTIAL" if repo.any_stage_failed(inv.id) else "COMPLETED"
                counts = repo.counts_by_state(inv.id)
                loaded_inv = repo.load(inv.id)
                if loaded_inv is not None and ctx.scanner_notes:
                    pol = dict(loaded_inv.policy or {})
                    pol["notes"] = list(dict.fromkeys([*(pol.get("notes") or []), *ctx.scanner_notes]))
                    loaded_inv.policy = pol
                repo.finalize_investigation(
                    inv.id,
                    status=final_status,
                    completeness=1.0 if final_status == "COMPLETED" else 0.75,
                    summary={
                        "counts": counts,
                        "stage_metrics": ckpt.model_dump(mode="json"),
                        "scanner_notes": ctx.scanner_notes,
                        "llm_calls": ctx.llm_call_records,
                    },
                )
                return final_status, counts

        final_status, counts = await asyncio.to_thread(_finish_sync)
        await self.events.done(inv.id, inv.user_id, final_status, counts)
        return final_status


def _mark_running_sync(session_factory: Any, inv_id: UUID, stage: str, iteration: int) -> None:
    with session_factory() as session:
        InvestigationRepository(session).mark_stage(inv_id, stage, "RUNNING", iteration=iteration)


def _complete_stage_sync(
    session_factory: Any,
    inv_id: UUID,
    stage: str,
    status: str,
    ckpt: InvestigationCheckpoint,
    *,
    output: dict[str, Any] | None = None,
    metrics: dict[str, Any] | None = None,
    reason: str | None = None,
) -> None:
    with session_factory() as session:
        InvestigationRepository(session).complete_stage(
            inv_id,
            stage,
            status,
            iteration=ckpt.iteration,
            output=output,
            metrics=metrics,
            reason=reason,
            checkpoint=ckpt,
        )


def _mark_and_complete_sync(
    session_factory: Any,
    inv_id: UUID,
    stage: str,
    status: str,
    ckpt: InvestigationCheckpoint,
    *,
    reason: str | None = None,
) -> None:
    with session_factory() as session:
        InvestigationRepository(session).complete_stage(
            inv_id,
            stage,
            status,
            iteration=ckpt.iteration,
            reason=reason,
            checkpoint=ckpt,
        )


def _finalize_sync(session_factory: Any, inv_id: UUID, *, status: str) -> None:
    with session_factory() as session:
        InvestigationRepository(session).finalize_investigation(inv_id, status=status)


def _schedule_retry_sync(session_factory: Any, inv_id: UUID, error_message: str) -> str:
    with session_factory() as session:
        return schedule_retry(session, inv_id, error_message=error_message)
