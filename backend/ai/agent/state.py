"""
Agent Execution State Primitive (task.md §12.1).

Maintains:
- Full conversation trajectory of the current agent investigation.
- Accumulated and deduplicated repository evidence.
- Real-time budget and elapsed time tracking.
- Provider and model telemetry metadata.
- Operational progress activity event stream.
"""

from __future__ import annotations

import time
from typing import Any
from uuid import UUID

from ai.agent.budget import AgentBudget
from ai.agent.policy import MAX_TOTAL_EVIDENCE_BYTES
from ai.agent.schemas import AgentActivityEvent, AgentEvidenceItem
from ai.llm.schemas import Message
from ai.schemas.grounding import normalize_citation_path


class AgentState:
    """
    Mutable state container for an active repository investigation turn.
    """

    def __init__(
        self,
        request_id: str,
        repository_id: UUID,
        question: str,
        user_id: str | None = None,
        history: list[Message] | None = None,
        budget: AgentBudget | None = None,
        max_evidence_bytes: int = MAX_TOTAL_EVIDENCE_BYTES,
    ) -> None:
        self.request_id = request_id
        self.repository_id = repository_id
        self.user_id = user_id
        self.question = question
        self.history = history or []
        self.messages: list[Message] = []
        self.evidence: list[AgentEvidenceItem] = []
        self.budget = budget or AgentBudget()
        self.max_evidence_bytes = max_evidence_bytes

        self.started_at: float = time.monotonic()
        self.completed_at: float | None = None
        self.stop_reason: str | None = None
        self.provider_used: str | None = None
        self.model_used: str | None = None
        self.activity_events: list[AgentActivityEvent] = []
        self.tool_failures: list[dict[str, Any]] = []

        # Deduplication index: (file_path, start_line, end_line) -> index in self.evidence
        self._evidence_keys: dict[tuple[str, int, int], int] = {}

    @staticmethod
    def _evidence_priority(item: AgentEvidenceItem) -> tuple[int, int]:
        src_rank = 2 if item.source_type in ("file_read", "symbol") else (1 if item.source_type == "caller" else 0)
        return (src_rank, len(item.content or ""))

    @staticmethod
    def _evidence_key(item: AgentEvidenceItem) -> tuple[str, int, int]:
        norm_path = normalize_citation_path(item.file_path) or (item.file_path or "").strip()
        return (norm_path, item.start_line, item.end_line)

    def _rebuild_evidence_keys(self) -> None:
        self._evidence_keys = {self._evidence_key(ev): idx for idx, ev in enumerate(self.evidence)}

    def add_evidence(self, items: list[AgentEvidenceItem]) -> int:
        """
        Add new evidence items, upgrading identical spans when fuller source reads arrive.

        Explicit tool-read evidence (``file_read`` / ``symbol``) can evict lower-priority
        ``retrieval`` items if ``max_evidence_bytes`` has been filled by initial search snippets.

        Returns:
            Count of newly accepted or upgraded evidence items.
        """
        added = 0
        current_bytes = sum(len(e.content.encode("utf-8")) for e in self.evidence)

        for item in items:
            key = self._evidence_key(item)
            if key in self._evidence_keys:
                existing_idx = self._evidence_keys[key]
                existing_item = self.evidence[existing_idx]
                if self._evidence_priority(item) > self._evidence_priority(existing_item):
                    existing_bytes = len(existing_item.content.encode("utf-8"))
                    new_bytes = len(item.content.encode("utf-8"))
                    if (current_bytes - existing_bytes) + new_bytes <= self.max_evidence_bytes:
                        self.evidence[existing_idx] = item
                        current_bytes = (current_bytes - existing_bytes) + new_bytes
                        added += 1
                continue

            item_bytes = len(item.content.encode("utf-8"))
            if current_bytes + item_bytes > self.max_evidence_bytes and item.source_type in ("file_read", "symbol"):
                evicted = False
                for idx in range(len(self.evidence) - 1, -1, -1):
                    if current_bytes + item_bytes <= self.max_evidence_bytes:
                        break
                    if self.evidence[idx].source_type == "retrieval":
                        removed = self.evidence.pop(idx)
                        current_bytes -= len(removed.content.encode("utf-8"))
                        evicted = True
                if evicted:
                    self._rebuild_evidence_keys()

            if current_bytes + item_bytes > self.max_evidence_bytes:
                # Truncate content along whole lines where possible, or skip if budget full
                remaining_bytes = max(0, self.max_evidence_bytes - current_bytes)
                if remaining_bytes > 256:
                    marker = "\n[... Evidence capacity reached ...]"
                    body_budget = max(1, remaining_bytes - len(marker.encode("utf-8")))
                    lines = item.content.splitlines()
                    kept_lines: list[str] = []
                    used = 0
                    for line in lines:
                        line_cost = len((line + "\n").encode("utf-8"))
                        if used + line_cost > body_budget:
                            break
                        kept_lines.append(line)
                        used += line_cost
                    if kept_lines:
                        item.content = "\n".join(kept_lines) + marker
                        item.end_line = max(item.start_line, item.start_line + len(kept_lines) - 1)
                    else:
                        truncated_body = item.content.encode("utf-8")[:body_budget].decode("utf-8", errors="ignore")
                        item.content = truncated_body + marker
                        item.end_line = item.start_line
                    item.is_truncated = True
                    key = self._evidence_key(item)
                    if key in self._evidence_keys:
                        existing_idx = self._evidence_keys[key]
                        existing_item = self.evidence[existing_idx]
                        if self._evidence_priority(item) > self._evidence_priority(existing_item):
                            existing_bytes = len(existing_item.content.encode("utf-8"))
                            new_bytes = len(item.content.encode("utf-8"))
                            if (current_bytes - existing_bytes) + new_bytes <= self.max_evidence_bytes:
                                self.evidence[existing_idx] = item
                                current_bytes = (current_bytes - existing_bytes) + new_bytes
                                added += 1
                        continue
                    self._evidence_keys[key] = len(self.evidence)
                    self.evidence.append(item)
                    current_bytes += len(item.content.encode("utf-8"))
                    added += 1
                continue

            self._evidence_keys[key] = len(self.evidence)
            self.evidence.append(item)
            current_bytes += item_bytes
            added += 1

        return added

    def record_tool_failure(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        status: str | None = None,
        error_message: str | None = None,
    ) -> None:
        """Record a failed tool invocation so downstream finalization reports retrieval gaps cleanly."""
        self.tool_failures.append(
            {
                "tool": tool_name,
                "arguments": dict(arguments or {}),
                "status": status or "error",
                "error": error_message or "Tool execution failed",
            }
        )

    def record_event(
        self,
        event_type: str,
        message: str,
        tool_name: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        """Record a structured operational activity event."""
        event = AgentActivityEvent(
            event_type=event_type,  # type: ignore[arg-type]
            message=message,
            tool_name=tool_name,
            data=data,
            timestamp=round(time.monotonic() - self.started_at, 3),
        )
        self.activity_events.append(event)
