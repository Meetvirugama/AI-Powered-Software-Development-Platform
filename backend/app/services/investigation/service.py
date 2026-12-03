"""Application service coordinating bug investigation lifecycle API operations."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import run_db
from app.core.errors import APIError, ErrorCode
from app.models.repository import Repository
from app.repositories.investigation_repository import InvestigationRepository
from app.schemas.investigation import (
    CancelInvestigationResponse,
    InvestigationHypothesisSummary,
    InvestigationListItem,
    InvestigationListResponse,
    InvestigationResultResponse,
    InvestigationStageStatusItem,
    InvestigationStatusResponse,
    RequeueInvestigationResponse,
    ResumeInvestigationResponse,
    StartInvestigationRequest,
    StartInvestigationResponse,
)
from app.services.investigation.models import InvestigationCheckpoint
from app.services.investigation.policy import resolve_effective_policy
from app.services.investigation.queue import wake_workers_nonblocking


class InvestigationService:
    """High-level entrypoints used by `/api/v1` investigation endpoints."""

    async def start(
        self,
        *,
        db: Session,
        repository_id: UUID,
        repo: Repository,
        user_id: UUID,
        payload: StartInvestigationRequest,
        idempotency_key: str | None = None,
    ) -> tuple[StartInvestigationResponse, bool]:
        settings = get_settings()
        if not getattr(settings, "investigations_enabled", False):
            raise APIError(
                503,
                ErrorCode.SERVICE_UNAVAILABLE,
                "Background bug investigations are currently disabled (INVESTIGATIONS_ENABLED=false).",
                retryable=False,
            )

        policy = resolve_effective_policy(
            mode=payload.mode,
            options=payload.options.model_dump(),
        )
        head_rev = (
            payload.scope.head_revision
            or getattr(repo, "active_commit_sha", None)
            or getattr(repo, "last_indexed_commit_sha", None)
            or getattr(repo, "default_branch", None)
            or "HEAD"
        )
        scope_dict = payload.scope.model_dump(exclude_none=True)

        daily_runs_cap = int(getattr(settings, "investigation_user_daily_runs", 20))
        daily_tokens_cap = int(getattr(settings, "investigation_user_daily_token_budget", 100_000))
        max_attempts = int(getattr(settings, "investigation_max_attempts", 4))

        def _create() -> tuple[Any, bool]:
            inv_repo = InvestigationRepository(db)
            if inv_repo.count_user_runs_today(user_id) >= daily_runs_cap:
                raise APIError(
                    429,
                    ErrorCode.RATE_LIMITED,
                    f"Daily investigation run quota ({daily_runs_cap}) exhausted for user.",
                    retryable=True,
                )
            if policy.llm_enabled and inv_repo.user_tokens_used_today(user_id) >= daily_tokens_cap:
                raise APIError(
                    429,
                    ErrorCode.RATE_LIMITED,
                    f"Daily investigation token budget ({daily_tokens_cap}) exhausted for user.",
                    retryable=True,
                )
            return inv_repo.create_or_get_existing(
                repository_id=repository_id,
                user_id=user_id,
                mode=policy.mode,
                scope=scope_dict,
                base_revision=payload.scope.base_revision,
                head_revision=str(head_rev)[:64],
                policy=policy.to_dict(),
                idempotency_key=idempotency_key,
                max_attempts=max_attempts,
            )

        inv, created = await run_db(db, _create)
        if created:
            wake_workers_nonblocking()

        resp = StartInvestigationResponse(
            investigation_id=str(inv.id),
            analysis_run_id=str(inv.analysis_run_id),
            status=str(inv.status),
            mode=str(inv.mode),
            head_revision=str(inv.head_revision),
            effective_policy=dict(inv.policy or policy.to_dict()),
            events_url=f"/api/v1/bug-investigations/{inv.id}/events",
        )
        return resp, created

    async def list_for_repository(
        self,
        *,
        db: Session,
        repository_id: UUID,
        offset: int = 0,
        limit: int = 20,
    ) -> InvestigationListResponse:
        def _list() -> tuple[list[Any], int]:
            return InvestigationRepository(db).list_for_repo(repository_id, offset=offset, limit=limit)

        rows, total = await run_db(db, _list)
        return InvestigationListResponse(
            items=[
                InvestigationListItem(
                    investigation_id=str(r.id),
                    analysis_run_id=str(r.analysis_run_id),
                    mode=str(r.mode),
                    status=str(r.status),
                    head_revision=str(r.head_revision),
                    completeness=r.completeness,
                    current_stage=r.current_stage,
                    created_at=r.created_at,
                    finished_at=r.finished_at,
                )
                for r in rows
            ],
            total=total,
            offset=offset,
            limit=limit,
        )

    async def get_status(
        self,
        *,
        db: Session,
        investigation_id: UUID,
    ) -> InvestigationStatusResponse | None:
        def _fetch() -> tuple[Any, list[Any], dict[str, int]] | None:
            inv_repo = InvestigationRepository(db)
            inv = inv_repo.load(investigation_id)
            if inv is None:
                return None
            return inv, inv_repo.list_stages(investigation_id), inv_repo.counts_by_state(investigation_id)

        fetched = await run_db(db, _fetch)
        if fetched is None:
            return None
        inv, stages, counts = fetched
        ckpt = InvestigationCheckpoint.model_validate(inv.checkpoint or {})
        pol = dict(inv.policy or {})
        return InvestigationStatusResponse(
            investigation_id=str(inv.id),
            analysis_run_id=str(inv.analysis_run_id),
            repository_id=str(inv.repository_id),
            mode=str(inv.mode),
            status=str(inv.status),
            current_stage=inv.current_stage,
            iteration=ckpt.iteration,
            completeness=inv.completeness,
            head_revision=str(inv.head_revision),
            base_revision=inv.base_revision,
            budget={
                "tokens_used": inv.tokens_used,
                "token_budget": pol.get("token_budget", 0),
                "llm_calls": inv.llm_calls,
                "runner_seconds": inv.runner_seconds,
            },
            stages=[
                InvestigationStageStatusItem(
                    stage=s.stage,
                    iteration=s.iteration,
                    status=s.status,
                    reason=s.reason,
                    duration_ms=(s.metrics or {}).get("duration_ms") if s.metrics else None,
                    output=s.output,
                )
                for s in stages
            ],
            counts=counts,
            error_message=inv.error_message,
            created_at=inv.created_at,
            started_at=inv.started_at,
            finished_at=inv.finished_at,
        )

    async def get_result(
        self,
        *,
        db: Session,
        investigation_id: UUID,
        include_refuted: bool = False,
    ) -> InvestigationResultResponse | None:
        def _fetch() -> tuple[Any, list[Any], dict[str, int]] | None:
            inv_repo = InvestigationRepository(db)
            inv = inv_repo.load(investigation_id)
            if inv is None:
                return None
            hyps = inv_repo.list_hypotheses(investigation_id, include_refuted=include_refuted)
            counts = inv_repo.counts_by_state(investigation_id)
            return inv, hyps, counts

        fetched = await run_db(db, _fetch)
        if fetched is None:
            return None
        inv, hyps, counts = fetched
        return InvestigationResultResponse(
            investigation_id=str(inv.id),
            status=str(inv.status),
            completeness=inv.completeness,
            hypotheses=[
                InvestigationHypothesisSummary(
                    hypothesis_id=str(h.id),
                    finding_id=str(h.finding_id) if h.finding_id else None,
                    fingerprint=h.fingerprint,
                    state=h.state,
                    finding_class=h.finding_class,
                    category=h.category,
                    rule_family=h.rule_family,
                    severity=h.severity,
                    confidence=h.confidence,
                    priority_score=h.priority_score,
                    claim=h.claim,
                    location={
                        "file_path": h.file_path,
                        "start_line": h.start_line,
                        "end_line": h.end_line,
                        "revision": inv.head_revision,
                    },
                )
                for h in hyps
            ],
            refuted_count=counts.get("REFUTED", 0),
            scanner_notes=list((inv.policy or {}).get("notes") or []),
        )

    async def cancel(self, *, db: Session, investigation_id: UUID) -> CancelInvestigationResponse | None:
        inv = await run_db(db, lambda: InvestigationRepository(db).request_cancel(investigation_id))
        if inv is None:
            return None
        return CancelInvestigationResponse(investigation_id=str(inv.id), status=str(inv.status))

    async def resume(self, *, db: Session, investigation_id: UUID) -> ResumeInvestigationResponse:
        def _resume() -> tuple[Any, list[str]]:
            inv_repo = InvestigationRepository(db)
            inv = inv_repo.load(investigation_id)
            if inv is None:
                raise APIError(404, ErrorCode.RESOURCE_NOT_FOUND, "Bug investigation not found.")
            if inv.status not in ("COMPLETED_PARTIAL", "FAILED", "CANCELLED"):
                raise APIError(
                    409,
                    ErrorCode.INVALID_STATE_TRANSITION,
                    f"Cannot resume investigation from state '{inv.status}'.",
                )
            ref_time = inv.finished_at or inv.updated_at or inv.created_at
            if ref_time is not None:
                ref_utc = ref_time if ref_time.tzinfo is not None else ref_time.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) - ref_utc > timedelta(hours=24):
                    raise APIError(
                        409,
                        ErrorCode.INVALID_STATE_TRANSITION,
                        "Investigation is older than 24h and cannot be resumed.",
                    )
            return inv_repo.request_resume(investigation_id)

        inv, stages = await run_db(db, _resume)
        wake_workers_nonblocking()
        return ResumeInvestigationResponse(
            investigation_id=str(inv.id),
            status=str(inv.status),
            stages_to_rerun=stages,
        )

    async def requeue(self, *, db: Session, investigation_id: UUID) -> RequeueInvestigationResponse:
        def _requeue() -> Any:
            inv_repo = InvestigationRepository(db)
            inv = inv_repo.load(investigation_id)
            if inv is None:
                raise APIError(404, ErrorCode.RESOURCE_NOT_FOUND, "Bug investigation not found.")
            if inv.status != "DEAD_LETTER":
                raise APIError(
                    409,
                    ErrorCode.INVALID_STATE_TRANSITION,
                    f"Only DEAD_LETTER investigations can be requeued (got '{inv.status}').",
                )
            return inv_repo.requeue_dead_letter(investigation_id)

        inv = await run_db(db, _requeue)
        wake_workers_nonblocking()
        return RequeueInvestigationResponse(investigation_id=str(inv.id), status=str(inv.status))
