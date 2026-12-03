"""Runtime InvestigationContext shared across stages during worker execution."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from app.models.bug_investigation import BugInvestigation
from app.services.investigation.models import InvestigationCheckpoint
from app.services.investigation.policy import InvestigationPolicy


@dataclass
class InvestigationContext:
    """In-memory execution context for a single claimed investigation job."""

    investigation_id: UUID
    repository_id: UUID
    user_id: UUID | None
    analysis_run_id: UUID
    head_revision: str
    base_revision: str | None
    scope: dict[str, Any]
    policy: InvestigationPolicy
    checkpoint: InvestigationCheckpoint
    session_factory: Any
    event_publisher: Any
    recon_data: dict[str, Any] = field(default_factory=dict)
    raw_candidates: list[dict[str, Any]] = field(default_factory=list)
    execution_paths: list[dict[str, Any]] = field(default_factory=list)
    analyzer_statuses: list[dict[str, Any]] = field(default_factory=list)
    llm_call_records: list[dict[str, Any]] = field(default_factory=list)
    scanner_notes: list[str] = field(default_factory=list)

    @classmethod
    def from_model(
        cls,
        inv: BugInvestigation,
        *,
        policy: InvestigationPolicy,
        checkpoint: InvestigationCheckpoint,
        session_factory: Any,
        event_publisher: Any,
    ) -> "InvestigationContext":
        return cls(
            investigation_id=inv.id,
            repository_id=inv.repository_id,
            user_id=inv.user_id,
            analysis_run_id=inv.analysis_run_id,
            head_revision=inv.head_revision,
            base_revision=inv.base_revision,
            scope=dict(inv.scope or {}),
            policy=policy,
            checkpoint=checkpoint,
            session_factory=session_factory,
            event_publisher=event_publisher,
            recon_data=dict(inv.recon or {}),
        )
