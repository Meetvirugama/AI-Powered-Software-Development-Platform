"""Core enums and value objects for the Autonomous Bug Investigation Engine."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field


class InvestigationMode(StrEnum):
    OFFLINE = "offline"
    HYBRID = "hybrid"
    DEEP = "deep"


class InvestigationStatus(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    RETRY = "RETRY"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELLED = "CANCELLED"
    COMPLETED = "COMPLETED"
    COMPLETED_PARTIAL = "COMPLETED_PARTIAL"
    FAILED = "FAILED"
    DEAD_LETTER = "DEAD_LETTER"


class StageStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"
    TIMED_OUT = "TIMED_OUT"


class HypothesisState(StrEnum):
    DETECTED = "DETECTED"
    INVESTIGATING = "INVESTIGATING"
    SUPPORTED = "SUPPORTED"
    REPRODUCED = "REPRODUCED"
    VERIFIED = "VERIFIED"
    REFUTED = "REFUTED"
    INCONCLUSIVE = "INCONCLUSIVE"
    NEEDS_CONTEXT = "NEEDS_CONTEXT"


class FindingClass(StrEnum):
    PATTERN = "PATTERN"
    HYPOTHESIS = "HYPOTHESIS"
    STATIC_VULN = "STATIC_VULN"


class InvestigationCheckpoint(BaseModel):
    """Resumable stage progress and budget counters for durable investigations."""

    schema_version: int = 1
    completed_stages: list[str] = Field(default_factory=list)
    current_stage: str | None = None
    iteration: int = 0
    pending_hypothesis_ids: list[UUID] = Field(default_factory=list)
    tokens_used: int = 0
    llm_calls: int = 0
    runner_seconds: float = 0.0
    snapshot_path: str | None = None
    snapshot_sha256: str | None = None


@dataclass
class AnalyzerRunStatus:
    """Execution telemetry and health status for a single deterministic or AI analyzer."""

    analyzer: str
    status: str  # SUCCEEDED | SKIPPED | FAILED | TIMED_OUT
    reason: str | None = None
    files_scanned: int = 0
    duration_ms: int = 0
    version: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "analyzer": self.analyzer,
            "status": self.status,
            "reason": self.reason,
            "files_scanned": self.files_scanned,
            "duration_ms": self.duration_ms,
            "version": self.version,
        }


@dataclass
class StageResult:
    """Standard return envelope emitted by investigation stage services."""

    status: StageStatus
    output: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None


class OracleSpec(BaseModel):
    """Engine-owned oracle definition describing how a hypothesis can be reproduced."""

    kind: str = Field(..., min_length=1)
    target_symbol: str | None = None
    expected_condition: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)


def compute_completeness(statuses: Sequence[AnalyzerRunStatus]) -> float:
    """Compute share of attempted analyzers that succeeded cleanly (0.0 to 1.0)."""
    attempted = [s for s in statuses if str(s.status).upper() != StageStatus.SKIPPED.value]
    if not attempted:
        return 1.0
    succeeded = sum(1 for s in attempted if str(s.status).upper() == StageStatus.SUCCEEDED.value)
    return round(succeeded / len(attempted), 3)
