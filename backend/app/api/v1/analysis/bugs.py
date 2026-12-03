"""
Bug Detection API endpoint (POST /api/v1/repositories/{repository_id}/detect-bugs).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.api.v1.analysis.common import (
    ANALYSIS_ERROR_RESPONSES,
    _get_service,
    _owned_repository_async,
    fresh_analysis_session,
    make_sse_response,
    stream_analysis_events,
)
from app.api.v1.dependencies import ensure_min_role
from app.core.database import get_db
from app.models.user import UserRole
from app.schemas.analysis import BugDetectionRequest, BugDetectionResponse
from app.services.explanation_orchestrator import record_analysis_run
from app.services.investigation.quick_scan import QuickScanPipeline

router = APIRouter(tags=["analysis"])


async def _execute_detect_bugs_pipeline(
    repository_id: UUID,
    payload: BugDetectionRequest,
    request: Request,
    db: Session,
    *,
    service: Any | None = None,
    on_stage: Callable[[str, str], Awaitable[None]] | None = None,
) -> BugDetectionResponse:
    """Thin HTTP adapter delegating synchronous Quick Scan execution to QuickScanPipeline."""
    return await QuickScanPipeline().run(
        repository_id=repository_id,
        payload=payload,
        request=request,
        db=db,
        service=service,
        on_stage=on_stage,
        record_run_fn=record_analysis_run,
    )


@router.post(
    "/repositories/{repository_id}/detect-bugs",
    response_model=BugDetectionResponse,
    responses=ANALYSIS_ERROR_RESPONSES,
    summary="Detect potential bugs using static analysis and AI reasoning",
    description=(
        "Scan an authorized repository file, symbol, or line range using deterministic AST/static rules "
        "and optional AI defect reasoning. Merges overlapping findings into `COMBINED`, redacts secret values, "
        "reports per-analyzer statuses, and ranks findings by severity."
    ),
)
async def detect_bugs(
    repository_id: UUID,
    payload: BugDetectionRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> BugDetectionResponse:
    """Execute the synchronous Quick Scan Bug Detection pipeline."""
    return await _execute_detect_bugs_pipeline(repository_id, payload, request, db)


@router.post(
    "/repositories/{repository_id}/detect-bugs/stream",
    summary="Stream stage progress and result for bug detection via Server-Sent Events",
    responses={**ANALYSIS_ERROR_RESPONSES, 200: {"content": {"text/event-stream": {}}}},
)
async def detect_bugs_stream(
    repository_id: UUID,
    payload: BugDetectionRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Stream real-time stage progress events followed by the final BugDetectionResponse."""
    ensure_min_role(request, UserRole.DEVELOPER)
    await _owned_repository_async(repository_id, request, db)
    service = (
        getattr(request.app.state, "bug_detection_service", None)
        if payload.include_static
        else (_get_service(request, "bug_detection_service", "Bug detection") if payload.include_ai else None)
    )

    async def _run(emit_stage: Callable[[str, str], Awaitable[None]]) -> BugDetectionResponse:
        with fresh_analysis_session(request) as stream_db:
            return await _execute_detect_bugs_pipeline(
                repository_id,
                payload,
                request,
                stream_db,
                service=service,
                on_stage=emit_stage,
            )

    return make_sse_response(stream_analysis_events(_run))
