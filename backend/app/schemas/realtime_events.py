"""Typed Pydantic schemas for real-time task SSE event payloads."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field


class TaskStatusUpdatedEvent(BaseModel):
    """Payload emitted for `task.status.updated` SSE events."""

    task_id: str = Field(..., min_length=1)
    status: str = Field(..., min_length=1)
    previous_status: str | None = None
    workflow_id: str | None = None
    current_step: str | None = None
    message: str | None = None
    timestamp: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class TaskStepUpdatedEvent(BaseModel):
    """Payload emitted for `task.step.updated` SSE events."""

    task_id: str = Field(..., min_length=1)
    workflow_id: str | None = None
    step_name: str = Field(..., min_length=1)
    step_status: str = Field(..., min_length=1)
    output: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    timestamp: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class ToolApprovalEvent(BaseModel):
    """Payload emitted for `tool.approval.requested` / `tool.approval.resolved` SSE events."""

    task_id: str = Field(..., min_length=1)
    approval_id: str = Field(..., min_length=1)
    tool_name: str = Field(..., min_length=1)
    decision: str = Field(..., min_length=1)
    risk_tier: str | None = None
    arguments_preview: dict[str, Any] = Field(default_factory=dict)
    reason: str | None = None
    timestamp: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


__all__ = [
    "TaskStatusUpdatedEvent",
    "TaskStepUpdatedEvent",
    "ToolApprovalEvent",
]
