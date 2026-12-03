"""FastAPI routes for durable background bug investigations (Phase 3 / §17)."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.v1.analysis.common import (
    ANALYSIS_ERROR_RESPONSES,
    _owned_repository_async,
    _request_user_id,
    make_sse_response,
)
from app.api.v1.dependencies import ensure_min_role
from app.core.database import get_db, run_db
from app.core.errors import APIError, ErrorCode
from app.models.user import UserRole
from app.repositories.investigation_repository import InvestigationRepository
from app.schemas.investigation import (
    CancelInvestigationResponse,
    HypothesisEvidenceResponse,
    HypothesisFeedbackRequest,
    HypothesisFeedbackResponse,
    InvestigationListResponse,
    InvestigationResultResponse,
    InvestigationStatusResponse,
    RequeueInvestigationResponse,
    ResumeInvestigationResponse,
    StartInvestigationRequest,
    StartInvestigationResponse,
)
from app.services.investigation.events import stream_investigation_sse
from app.services.investigation.service import InvestigationService

router = APIRouter(tags=["investigations"])


def _get_service(request: Request) -> InvestigationService:
    svc = getattr(request.app.state, "investigation_service", None)
    return svc if isinstance(svc, InvestigationService) else InvestigationService()


async def _owned_investigation_repo(
    investigation_id: UUID,
    request: Request,
    db: Session,
) -> InvestigationStatusResponse:
    svc = _get_service(request)
    status_resp = await svc.get_status(db=db, investigation_id=investigation_id)
    if status_resp is None:
        raise APIError(404, ErrorCode.RESOURCE_NOT_FOUND, "Bug investigation not found.")
    await _owned_repository_async(UUID(status_resp.repository_id), request, db)
    return status_resp


@router.post(
    "/repositories/{repository_id}/bug-investigations",
    response_model=StartInvestigationResponse,
    responses=ANALYSIS_ERROR_RESPONSES,
    summary="Start a durable background bug investigation",
)
async def start_bug_investigation(
    repository_id: UUID,
    payload: StartInvestigationRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> StartInvestigationResponse:
    ensure_min_role(request, UserRole.DEVELOPER)
    repo = await _owned_repository_async(repository_id, request, db)
    user_id = _request_user_id(request)

    result, created = await _get_service(request).start(
        db=db,
        repository_id=repository_id,
        repo=repo,
        user_id=user_id,
        payload=payload,
        idempotency_key=idempotency_key,
    )
    response.status_code = 202 if created else 200
    response.headers["Location"] = f"/api/v1/bug-investigations/{result.investigation_id}"
    return result


@router.get(
    "/repositories/{repository_id}/bug-investigations",
    response_model=InvestigationListResponse,
    responses=ANALYSIS_ERROR_RESPONSES,
    summary="List bug investigations for an authorized repository",
)
async def list_bug_investigations(
    repository_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
) -> InvestigationListResponse:
    await _owned_repository_async(repository_id, request, db)
    return await _get_service(request).list_for_repository(
        db=db, repository_id=repository_id, offset=offset, limit=limit
    )


@router.get(
    "/bug-investigations/{investigation_id}",
    response_model=InvestigationStatusResponse,
    responses=ANALYSIS_ERROR_RESPONSES,
    summary="Get bug investigation progress, stages, counts, and completeness",
)
async def get_bug_investigation_status(
    investigation_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
) -> InvestigationStatusResponse:
    return await _owned_investigation_repo(investigation_id, request, db)


@router.get(
    "/bug-investigations/{investigation_id}/result",
    response_model=InvestigationResultResponse,
    responses=ANALYSIS_ERROR_RESPONSES,
    summary="Get ranked hypotheses for a bug investigation",
)
async def get_bug_investigation_result(
    investigation_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    include_refuted: bool = Query(default=False),
) -> InvestigationResultResponse:
    await _owned_investigation_repo(investigation_id, request, db)
    res = await _get_service(request).get_result(
        db=db, investigation_id=investigation_id, include_refuted=include_refuted
    )
    if res is None:
        raise APIError(404, ErrorCode.RESOURCE_NOT_FOUND, "Bug investigation not found.")
    return res


@router.get(
    "/bug-investigations/{investigation_id}/events",
    summary="Stream bug investigation progress via SSE with Last-Event-ID resume and DB fallback",
)
async def stream_bug_investigation_events(
    investigation_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
    last_event_id_q: str | None = Query(default=None, alias="last_event_id"),
    last_event_id_hdr: str | None = Header(default=None, alias="Last-Event-ID"),
) -> StreamingResponse:
    await _owned_investigation_repo(investigation_id, request, db)
    user_id = _request_user_id(request)
    cursor = last_event_id_hdr or last_event_id_q
    svc = _get_service(request)

    async def _load_state(inv_uuid: UUID) -> dict | None:
        st = await svc.get_status(db=db, investigation_id=inv_uuid)
        return st.model_dump(mode="json") if st is not None else None

    return make_sse_response(
        stream_investigation_sse(
            investigation_id=investigation_id,
            user_id=user_id,
            load_state_fn=_load_state,
            last_event_id=cursor,
        )
    )


@router.post(
    "/bug-investigations/{investigation_id}/cancel",
    response_model=CancelInvestigationResponse,
    status_code=202,
    responses=ANALYSIS_ERROR_RESPONSES,
    summary="Cancel a queued or running bug investigation",
)
async def cancel_bug_investigation(
    investigation_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
) -> CancelInvestigationResponse:
    ensure_min_role(request, UserRole.DEVELOPER)
    await _owned_investigation_repo(investigation_id, request, db)
    res = await _get_service(request).cancel(db=db, investigation_id=investigation_id)
    if res is None:
        raise APIError(404, ErrorCode.RESOURCE_NOT_FOUND, "Bug investigation not found.")
    return res


@router.post(
    "/bug-investigations/{investigation_id}/resume",
    response_model=ResumeInvestigationResponse,
    status_code=202,
    responses=ANALYSIS_ERROR_RESPONSES,
    summary="Resume a partial, failed, or cancelled bug investigation from checkpoint",
)
async def resume_bug_investigation(
    investigation_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
) -> ResumeInvestigationResponse:
    ensure_min_role(request, UserRole.DEVELOPER)
    await _owned_investigation_repo(investigation_id, request, db)
    return await _get_service(request).resume(db=db, investigation_id=investigation_id)


@router.post(
    "/admin/bug-investigations/{investigation_id}/requeue",
    response_model=RequeueInvestigationResponse,
    responses=ANALYSIS_ERROR_RESPONSES,
    summary="Requeue a DEAD_LETTER investigation (Admin only)",
)
async def requeue_bug_investigation(
    investigation_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
) -> RequeueInvestigationResponse:
    ensure_min_role(request, UserRole.ADMIN)
    return await _get_service(request).requeue(db=db, investigation_id=investigation_id)


@router.get(
    "/bug-investigations/{investigation_id}/hypotheses/{hypothesis_id}/evidence",
    response_model=HypothesisEvidenceResponse,
    responses=ANALYSIS_ERROR_RESPONSES,
    summary="Get typed evidence, execution path nodes/edges, and state transitions for a hypothesis",
)
async def get_hypothesis_evidence(
    investigation_id: UUID,
    hypothesis_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
) -> HypothesisEvidenceResponse:
    await _owned_investigation_repo(investigation_id, request, db)
    res = await _get_service(request).get_hypothesis_evidence(
        db=db, investigation_id=investigation_id, hypothesis_id=hypothesis_id
    )
    if res is None:
        raise APIError(404, ErrorCode.RESOURCE_NOT_FOUND, "Bug hypothesis not found.")
    return res


@router.post(
    "/bug-investigations/{investigation_id}/hypotheses/{hypothesis_id}/feedback",
    response_model=HypothesisFeedbackResponse,
    responses=ANALYSIS_ERROR_RESPONSES,
    summary="Submit developer verdict (e.g., FALSE_POSITIVE) for a hypothesis",
)
async def submit_hypothesis_feedback(
    investigation_id: UUID,
    hypothesis_id: UUID,
    payload: HypothesisFeedbackRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> HypothesisFeedbackResponse:
    ensure_min_role(request, UserRole.DEVELOPER)
    await _owned_investigation_repo(investigation_id, request, db)
    user_id = _request_user_id(request)
    res = await _get_service(request).submit_hypothesis_feedback(
        db=db,
        investigation_id=investigation_id,
        hypothesis_id=hypothesis_id,
        user_id=user_id,
        verdict=payload.verdict,
        comment=payload.comment,
    )
    if res is None:
        raise APIError(404, ErrorCode.RESOURCE_NOT_FOUND, "Bug hypothesis not found.")
    return res
