"""Pydantic API schemas for durable background bug investigations (Phase 3 / §17)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

InvestigationScopeKind = Literal["repository", "paths", "diff", "symbol"]
InvestigationModeLiteral = Literal["offline", "hybrid", "deep"]


class InvestigationScopeSchema(BaseModel):
    """Target scope definition for a bug investigation."""

    kind: InvestigationScopeKind = Field(default="repository")
    paths: list[str] = Field(default_factory=list)
    path: str | None = Field(default=None)
    symbol: str | None = Field(default=None)
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)
    base_revision: str | None = Field(default=None, max_length=64)
    head_revision: str | None = Field(default=None, max_length=64)


class InvestigationOptionsSchema(BaseModel):
    """Execution controls and quotas requested by the client."""

    max_hypotheses: int = Field(default=30, ge=1, le=200)
    reproduce: bool = Field(default=True)
    propose_fixes: bool = Field(default=True)
    token_budget: int = Field(default=20_000, ge=0, le=500_000)
    min_severity: Literal["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"] = Field(default="MEDIUM")


class StartInvestigationRequest(BaseModel):
    """Payload for `POST /api/v1/repositories/{repository_id}/bug-investigations`."""

    mode: InvestigationModeLiteral = Field(default="offline")
    scope: InvestigationScopeSchema = Field(default_factory=InvestigationScopeSchema)
    options: InvestigationOptionsSchema = Field(default_factory=InvestigationOptionsSchema)


class StartInvestigationResponse(BaseModel):
    """Immediate acceptance envelope returned when enqueuing or deduplicating an investigation."""

    investigation_id: str
    analysis_run_id: str
    status: str
    mode: str
    head_revision: str
    effective_policy: dict[str, Any] = Field(default_factory=dict)
    events_url: str


class InvestigationStageStatusItem(BaseModel):
    stage: str
    iteration: int = 0
    status: str
    reason: str | None = None
    duration_ms: int | None = None
    output: dict[str, Any] | None = None


class InvestigationStatusResponse(BaseModel):
    """Detailed progress and stage summary for `GET /bug-investigations/{investigation_id}`."""

    investigation_id: str
    analysis_run_id: str
    repository_id: str
    mode: str
    status: str
    current_stage: str | None = None
    iteration: int = 0
    completeness: float | None = None
    head_revision: str
    base_revision: str | None = None
    budget: dict[str, Any] = Field(default_factory=dict)
    stages: list[InvestigationStageStatusItem] = Field(default_factory=list)
    counts: dict[str, int] = Field(default_factory=dict)
    error_message: str | None = None
    created_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


class InvestigationHypothesisSummary(BaseModel):
    hypothesis_id: str
    finding_id: str | None = None
    fingerprint: str
    state: str
    finding_class: str
    category: str
    rule_family: str
    severity: str
    confidence: float
    priority_score: int | None = None
    claim: str
    location: dict[str, Any] = Field(default_factory=dict)


class InvestigationResultResponse(BaseModel):
    """Ranked investigation hypotheses for `GET /bug-investigations/{investigation_id}/result`."""

    investigation_id: str
    status: str
    completeness: float | None = None
    hypotheses: list[InvestigationHypothesisSummary] = Field(default_factory=list)
    findings: list[dict[str, Any]] = Field(default_factory=list)
    refuted_count: int = 0
    scanner_notes: list[str] = Field(default_factory=list)


class InvestigationListItem(BaseModel):
    investigation_id: str
    analysis_run_id: str
    mode: str
    status: str
    head_revision: str
    completeness: float | None = None
    current_stage: str | None = None
    created_at: datetime | None = None
    finished_at: datetime | None = None


class InvestigationListResponse(BaseModel):
    items: list[InvestigationListItem] = Field(default_factory=list)
    total: int = 0
    offset: int = 0
    limit: int = 20


class CancelInvestigationResponse(BaseModel):
    investigation_id: str
    status: str


class ResumeInvestigationResponse(BaseModel):
    investigation_id: str
    status: str
    stages_to_rerun: list[str] = Field(default_factory=list)


class RequeueInvestigationResponse(BaseModel):
    investigation_id: str
    status: str


class InvestigationEvidenceItem(BaseModel):
    evidence_id: str
    kind: str
    polarity: str
    decisive: bool
    deterministic: bool
    static_approximation: bool
    weight: float
    file_path: str | None = None
    start_line: int | None = None
    end_line: int | None = None
    snippet: str | None = None
    producer: str
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime | None = None


class InvestigationTransitionItem(BaseModel):
    transition_id: str
    from_state: str
    to_state: str
    rule_id: str
    actor: str
    evidence_ids: list[str] = Field(default_factory=list)
    created_at: datetime | None = None


class HypothesisEvidenceResponse(BaseModel):
    investigation_id: str
    hypothesis_id: str
    state: str
    confidence: float
    priority_score: int | None = None
    oracle: dict[str, Any] | None = None
    evidence: list[InvestigationEvidenceItem] = Field(default_factory=list)
    transitions: list[InvestigationTransitionItem] = Field(default_factory=list)


class HypothesisFeedbackRequest(BaseModel):
    verdict: Literal["FALSE_POSITIVE", "CONFIRMED", "WONT_FIX"]
    comment: str | None = Field(default=None, max_length=1000)


class HypothesisFeedbackResponse(BaseModel):
    hypothesis_id: str
    state: str
    rule_id: str | None = None
