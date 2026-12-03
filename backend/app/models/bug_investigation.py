"""SQLAlchemy ORM models for the Autonomous Bug Investigation Engine (Phase 1 / E1)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, List, Optional

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    false as sa_false,
    func,
    text,
    true as sa_true,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.base import TimestampedModel

JSONType = JSON().with_variant(JSONB(astext_type=Text()), "postgresql")
UUIDType = UUID(as_uuid=True)


class BugInvestigation(TimestampedModel, Base):
    """Durable background bug investigation run linked to an AnalysisRun."""

    __tablename__ = "bug_investigations"

    analysis_run_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType,
        ForeignKey("analysis_runs.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType,
        ForeignKey("repositories.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    parent_task_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType,
        ForeignKey("tasks.id", ondelete="SET NULL"),
        nullable=True,
    )
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    scope: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False)
    scope_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    base_revision: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    head_revision: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="QUEUED",
        server_default="QUEUED",
    )
    current_stage: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    policy: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False)
    recon: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    checkpoint: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    summary: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    completeness: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    idempotency_key: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa_false(),
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=4, server_default="4")
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    lease_owner: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    tokens_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    llm_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    runner_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    stages: Mapped[List["BugInvestigationStage"]] = relationship(
        "BugInvestigationStage",
        back_populates="investigation",
        cascade="all, delete-orphan",
    )
    hypotheses: Mapped[List["BugHypothesis"]] = relationship(
        "BugHypothesis",
        back_populates="investigation",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        CheckConstraint("mode IN ('offline','hybrid','deep')", name="ck_bug_inv_mode"),
        Index("ix_bug_inv_claim", "status", "available_at"),
        Index("ix_bug_inv_lease", "status", "lease_expires_at"),
        Index("ix_bug_inv_repo_created", "repository_id", "created_at"),
        Index(
            "uq_bug_inv_idem",
            "user_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
            sqlite_where=text("idempotency_key IS NOT NULL"),
        ),
        Index(
            "uq_bug_inv_active",
            "repository_id",
            "head_revision",
            "scope_hash",
            "mode",
            unique=True,
            postgresql_where=text("status IN ('QUEUED','RUNNING','RETRY','CANCEL_REQUESTED')"),
            sqlite_where=text("status IN ('QUEUED','RUNNING','RETRY','CANCEL_REQUESTED')"),
        ),
    )


class BugInvestigationStage(Base):
    """Per-stage execution status, metrics, and checkpoints inside an investigation."""

    __tablename__ = "bug_investigation_stages"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    investigation_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType,
        ForeignKey("bug_investigations.id", ondelete="CASCADE"),
        nullable=False,
    )
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    iteration: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    output: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    metrics: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    investigation: Mapped["BugInvestigation"] = relationship("BugInvestigation", back_populates="stages")

    __table_args__ = (
        UniqueConstraint("investigation_id", "stage", "iteration", name="uq_bug_stage_iter"),
    )


class BugHypothesis(TimestampedModel, Base):
    """A falsifiable bug claim tracked across verification, reproduction, and fix validation."""

    __tablename__ = "bug_hypotheses"

    investigation_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType,
        ForeignKey("bug_investigations.id", ondelete="CASCADE"),
        nullable=False,
    )
    repository_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType,
        ForeignKey("repositories.id", ondelete="CASCADE"),
        nullable=False,
    )
    finding_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType,
        ForeignKey("analysis_findings.id", ondelete="SET NULL"),
        nullable=True,
    )
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    rule_family: Mapped[str] = mapped_column(String(64), nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    finding_class: Mapped[str] = mapped_column(String(24), nullable=False)
    state: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="DETECTED",
        server_default="DETECTED",
    )
    claim: Mapped[str] = mapped_column(Text, nullable=False)
    file_path: Mapped[str] = mapped_column(String(1024), nullable=False)
    start_line: Mapped[int] = mapped_column(Integer, nullable=False)
    end_line: Mapped[int] = mapped_column(Integer, nullable=False)
    symbol_qualname: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    oracle: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    plan: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    priority_score: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    evidence_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    origin: Mapped[str] = mapped_column(String(16), nullable=False)

    investigation: Mapped["BugInvestigation"] = relationship("BugInvestigation", back_populates="hypotheses")
    transitions: Mapped[List["BugHypothesisTransition"]] = relationship(
        "BugHypothesisTransition",
        back_populates="hypothesis",
        cascade="all, delete-orphan",
    )
    evidence_items: Mapped[List["BugEvidence"]] = relationship(
        "BugEvidence",
        back_populates="hypothesis",
        cascade="all, delete-orphan",
    )
    reproductions: Mapped[List["BugReproduction"]] = relationship(
        "BugReproduction",
        back_populates="hypothesis",
        cascade="all, delete-orphan",
    )
    fix_proposals: Mapped[List["BugFixProposal"]] = relationship(
        "BugFixProposal",
        back_populates="hypothesis",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        UniqueConstraint("investigation_id", "fingerprint", name="uq_bug_hyp_fp"),
        Index("ix_bug_hyp_repo_fp", "repository_id", "fingerprint"),
        Index("ix_bug_hyp_inv_state", "investigation_id", "state"),
    )


class BugHypothesisTransition(Base):
    """Immutable audit log of verification-engine transitions on a hypothesis."""

    __tablename__ = "bug_hypothesis_transitions"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    hypothesis_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType,
        ForeignKey("bug_hypotheses.id", ondelete="CASCADE"),
        nullable=False,
    )
    from_state: Mapped[str] = mapped_column(String(24), nullable=False)
    to_state: Mapped[str] = mapped_column(String(24), nullable=False)
    rule_id: Mapped[str] = mapped_column(String(16), nullable=False)
    evidence_ids: Mapped[list[Any]] = mapped_column(JSONType, nullable=False)
    actor: Mapped[str] = mapped_column(String(16), nullable=False, default="engine", server_default="engine")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    hypothesis: Mapped["BugHypothesis"] = relationship("BugHypothesis", back_populates="transitions")

    __table_args__ = (
        Index("ix_bug_trans_hyp", "hypothesis_id", "created_at"),
    )


class BugEvidence(Base):
    """Typed, located, attributed observation supporting or contradicting a hypothesis."""

    __tablename__ = "bug_evidence"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    hypothesis_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType,
        ForeignKey("bug_hypotheses.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    polarity: Mapped[str] = mapped_column(String(12), nullable=False)
    decisive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=sa_false())
    deterministic: Mapped[bool] = mapped_column(Boolean, nullable=False)
    static_approximation: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=sa_true(),
    )
    weight: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    file_path: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    start_line: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    start_col: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    end_line: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    end_col: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    revision: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    snippet: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    producer: Mapped[str] = mapped_column(String(128), nullable=False)
    producer_version: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False)
    dedup_key: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    hypothesis: Mapped["BugHypothesis"] = relationship("BugHypothesis", back_populates="evidence_items")

    __table_args__ = (
        UniqueConstraint("hypothesis_id", "dedup_key", name="uq_bug_evidence_dedup"),
        Index("ix_bug_evidence_hyp_kind", "hypothesis_id", "kind"),
    )


class BugReproduction(Base):
    """Sandboxed execution record for reproducing a defect hypothesis."""

    __tablename__ = "bug_reproductions"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    hypothesis_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType,
        ForeignKey("bug_hypotheses.id", ondelete="CASCADE"),
        nullable=False,
    )
    strategy: Mapped[str] = mapped_column(String(24), nullable=False)
    test_path: Mapped[str] = mapped_column(String(512), nullable=False)
    test_code: Mapped[str] = mapped_column(Text, nullable=False)
    command: Mapped[Any] = mapped_column(JSONType, nullable=False)
    outcome: Mapped[str] = mapped_column(String(24), nullable=False)
    runs: Mapped[Any] = mapped_column(JSONType, nullable=False)
    environment: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    stdout_tail: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    stderr_tail: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    runner_workspace_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    llm_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    hypothesis: Mapped["BugHypothesis"] = relationship("BugHypothesis", back_populates="reproductions")

    __table_args__ = (
        Index("ix_bug_repro_hyp", "hypothesis_id", "created_at"),
    )


class BugFixProposal(Base):
    """Candidate patch generated and differentially verified for a reproduced hypothesis."""

    __tablename__ = "bug_fix_proposals"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=uuid.uuid4)
    hypothesis_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType,
        ForeignKey("bug_hypotheses.id", ondelete="CASCADE"),
        nullable=False,
    )
    origin: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="PROPOSED",
        server_default="PROPOSED",
    )
    diff: Mapped[str] = mapped_column(Text, nullable=False)
    diff_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    edit_blocks: Mapped[Any] = mapped_column(JSONType, nullable=False)
    files: Mapped[Any] = mapped_column(JSONType, nullable=False)
    root_cause: Mapped[str] = mapped_column(Text, nullable=False)
    explanation: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    validation: Mapped[Optional[dict[str, Any]]] = mapped_column(JSONType, nullable=True)
    task_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType,
        ForeignKey("tasks.id", ondelete="SET NULL"),
        nullable=True,
    )
    decided_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUIDType,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    decided_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    hypothesis: Mapped["BugHypothesis"] = relationship("BugHypothesis", back_populates="fix_proposals")

    __table_args__ = (
        UniqueConstraint("hypothesis_id", "diff_hash", name="uq_bug_fix_diff"),
    )
