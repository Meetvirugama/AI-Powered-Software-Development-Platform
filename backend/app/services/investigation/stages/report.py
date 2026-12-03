"""Stage 11: Final Report & Materialization (`report`)."""

from __future__ import annotations

import asyncio

from app.repositories.investigation_repository import InvestigationRepository
from app.services.investigation.context import InvestigationContext
from app.services.investigation.models import AnalyzerRunStatus, StageResult, StageStatus, compute_completeness


def _materialize_sync(ctx: InvestigationContext) -> tuple[int, dict[str, int], float]:
    with ctx.session_factory() as session:
        repo = InvestigationRepository(session)
        written = repo.materialize_findings(ctx.investigation_id)
        counts = repo.counts_by_state(ctx.investigation_id)
        statuses = [
            AnalyzerRunStatus(
                analyzer=str(s.get("analyzer") or "unknown"),
                status=str(s.get("status") or "SUCCEEDED"),
                reason=s.get("reason"),
                files_scanned=int(s.get("files_scanned") or 0),
                duration_ms=int(s.get("duration_ms") or 0),
            )
            for s in ctx.analyzer_statuses
        ]
        completeness = compute_completeness(statuses) if statuses else 1.0
        return written, counts, completeness


async def run_report_stage(ctx: InvestigationContext) -> StageResult:
    """Materialize hypotheses into AnalysisFinding records and compute final completeness."""
    written, counts, completeness = await asyncio.to_thread(_materialize_sync, ctx)
    return StageResult(
        status=StageStatus.SUCCEEDED,
        output={"findings_written": written, "counts": counts, "completeness": completeness},
        metrics={"completeness": completeness},
    )
