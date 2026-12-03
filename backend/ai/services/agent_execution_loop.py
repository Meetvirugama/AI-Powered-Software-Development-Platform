"""Agent Execution Loop & Anti-Cyclic Loop Detector.

Owner: Meet (Week 3 Day 3: Agent execution loop executing approved plan steps with loop detection)
Reference: Docs/week3.md §6 F33, F34 & §8 Day 3.

Key Responsibilities:
1. AgentExecutionLoop:
   - Traverses validated StructuredPlan steps in dependency (topological) order.
   - Dispatches safe workspace operations via WorkspaceManager and WorkspaceToolPolicyBridge.
   - Enforces execution prerequisites: task must be APPROVED / WORKSPACE_SETUP / IN_USE.
   - Records chronological timeline events for each step lifecycle state.
2. Anti-Cyclic Loop Detector:
   - Fingerprints action signatures (step_id, action_type, target_files, arguments).
   - Detects immediate duplicate actions and repeating cyclic oscillations (N-grams).
   - Enforces hard iteration limits to prevent infinite execution and token exhaustion.
   - Fails safely on loop detection, emitting LOOP_DETECTED timeline events.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import TYPE_CHECKING, Any

from app.core.input_security import validate_repo_relative_path
from app.core.secret_redaction import redact
from app.schemas.plan import PlanStep, StructuredPlan
from app.schemas.workspace import (
    TestOutcomeStatus,
    WorkspaceCommandRequest,
    WorkspaceExecutionEventType,
    WorkspaceStatus,
    WorkspaceTestExecutionRequest,
)
from sandbox.exceptions import (
    WorkspaceError,
    WorkspaceStateError,
)

from ai.services.execution_verifier import ExecutionVerifier, StepVerificationOutcome
from ai.security.taint_policy import TaintPolicyEngine, get_taint_policy_engine, PolicyDecision

if TYPE_CHECKING:
    from sandbox.workspace_manager import WorkspaceManager

logger = logging.getLogger(__name__)


class StepExecutionStatus(str, Enum):
    """Lifecycle status for an individual plan step execution."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    LOOP_DETECTED = "LOOP_DETECTED"


class LoopDetectedError(WorkspaceError):
    """Raised when repetitive cyclic execution is detected in the agent execution loop."""


@dataclass(frozen=True)
class ActionFingerprint:
    """Deterministic fingerprint representing an agent step action."""

    step_id: str
    action_type: str
    target_files: tuple[str, ...]
    payload_hash: str


@dataclass
class StepExecutionRecord:
    """Execution telemetry record for an individual plan step."""

    step_id: str
    action_type: str
    status: StepExecutionStatus
    target_files: list[str] = field(default_factory=list)
    output: Any = None
    error_message: str | None = None
    duration_ms: float = 0.0
    attempts: int = 1
    started_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    completed_at: str | None = None
    verification_outcome: StepVerificationOutcome | None = None
    synthesis_attempts: int = 0
    patch_hashes: list[str] = field(default_factory=list)
    validation_status: str | None = None
    changed_files: list[str] = field(default_factory=list)
    failure_category: str | None = None
    agent_role: str | None = None


@dataclass
class AgentExecutionResult:
    """Overall outcome of an AgentExecutionLoop run."""

    task_id: str
    status: StepExecutionStatus
    steps_executed: list[StepExecutionRecord]
    loop_detected: bool = False
    cycle_detected: bool = False
    cycle_length: int = 0
    total_iterations: int = 0
    total_duration_ms: float = 0.0
    error_message: str | None = None


class LoopDetector:
    """Detects infinite loops, repeated identical actions, and cyclic oscillations."""

    def __init__(self, max_cycle_repetitions: int = 2, max_cycle_window: int = 4) -> None:
        self.max_cycle_repetitions = max_cycle_repetitions
        self.max_cycle_window = max_cycle_window
        self._history: list[ActionFingerprint] = []

    def fingerprint_action(
        self,
        step_id: str,
        action_type: str,
        target_files: Sequence[str],
        content_or_args: Any = None,
    ) -> ActionFingerprint:
        """Create a deterministic hash fingerprint of an action invocation."""
        normalized_files = tuple(sorted(str(f).strip() for f in target_files))
        try:
            serialized = json.dumps(content_or_args, sort_keys=True, default=str)
        except Exception:  # noqa: BLE001
            serialized = str(content_or_args)
        payload_hash = hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]
        return ActionFingerprint(
            step_id=step_id,
            action_type=action_type.lower(),
            target_files=normalized_files,
            payload_hash=payload_hash,
        )

    def record_and_check(self, fingerprint: ActionFingerprint) -> tuple[bool, int]:
        """Record an action and return (is_loop_detected, cycle_length)."""
        self._history.append(fingerprint)
        n = len(self._history)

        # Check for immediate identical repeat
        if n >= 2 and self._history[-1] == self._history[-2] and self.max_cycle_repetitions <= 1:
            return True, 1

        # Check for repeating cycles of length k from 1 up to max_cycle_window
        for k in range(1, min(self.max_cycle_window + 1, n // self.max_cycle_repetitions + 1)):
            is_cycle = True
            latest_segment = self._history[-k:]
            for rep in range(1, self.max_cycle_repetitions):
                start = -k * (rep + 1)
                end = -k * rep
                if self._history[start:end] != latest_segment:
                    is_cycle = False
                    break
            if is_cycle:
                logger.warning(
                    "agent_cycle_detected",
                    extra={"cycle_length": k, "repetitions": self.max_cycle_repetitions},
                )
                return True, k

        return False, 0

    def reset(self) -> None:
        """Clear action history."""
        self._history.clear()


class AgentExecutionLoop:
    """Executes approved structured plan steps with anti-cyclic loop detection."""

    def __init__(
        self,
        workspace_manager: WorkspaceManager,
        *,
        max_iterations: int = 25,
        max_cycle_repetitions: int = 2,
        tool_router: Any = None,
        execution_verifier: ExecutionVerifier | None = None,
        forbidden_files: Sequence[str] | None = None,
        edit_synthesizer: Any = None,
        policy_engine: TaintPolicyEngine | None = None,
        dispatcher: Any = None,
    ) -> None:
        from agent.specialized.dispatcher import AgentDispatcher

        self.workspace_manager = workspace_manager
        self.max_iterations = max_iterations
        self.max_cycle_repetitions = max_cycle_repetitions
        self.tool_router = tool_router
        self.execution_verifier = execution_verifier or ExecutionVerifier()
        self.forbidden_files = list(forbidden_files or [])
        self.edit_synthesizer = edit_synthesizer
        self.policy_engine = policy_engine or get_taint_policy_engine()
        self.dispatcher = dispatcher or AgentDispatcher()
        self._local = threading.local()
        self._task_user_ids: dict[str, str] = {}

    def _should_use_router(self, tool_name: str) -> bool:
        router = self.tool_router
        if router is None or not callable(getattr(router, "route", None)):
            return False
        registry = getattr(router, "registry", None)
        has_tool_fn = getattr(registry, "has_tool", None) if registry is not None else None
        if callable(has_tool_fn):
            has_tool_res = has_tool_fn(tool_name)
            if isinstance(has_tool_res, bool):
                return has_tool_res
            return False
        tools_map = getattr(router, "_tools", None)
        if isinstance(tools_map, Mapping):
            return tool_name in tools_map
        return True

    def _route_tool(
        self,
        *,
        task_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        repository_id: str | None = None,
        approvals: Sequence[Any] | None = None,
        provenance_ids: Sequence[str] | None = None,
        user_id: str | None = None,
    ) -> Any:
        from agent.tools.models import ToolRequest

        payload = {"task_id": task_id, **arguments}
        effective_user_id = (
            user_id
            or getattr(self._local, "user_id", None)
            or self._task_user_ids.get(str(task_id))
        )
        state: dict[str, Any] = {
            "task_id": task_id,
            "repository_id": repository_id,
            "approvals": list(approvals or []),
        }
        if effective_user_id:
            state["user_id"] = str(effective_user_id)
        return self.tool_router.route(
            ToolRequest(
                tool_name=tool_name,
                arguments=payload,
                provenance_ids=list(provenance_ids or ()),
            ),
            agent_state=state,
        )

    def _resolve_step_dependencies(self, steps: Sequence[PlanStep]) -> list[PlanStep]:
        """Validate step dependency DAG strictly; rejects cycles, missing IDs, or self-dependencies."""
        step_list = list(steps)
        if not step_list:
            return []

        # 1. Reject self-dependencies and dangling/missing dependency IDs (task.md §6 item 2)
        known_ids = {s.step_id for s in step_list}
        for s in step_list:
            deps = getattr(s, "dependencies", []) or getattr(s, "depends_on", []) or []
            if s.step_id in deps:
                raise ValueError(f"Self-dependency detected: Step '{s.step_id}' cannot depend on itself.")
            for dep in deps:
                if dep not in known_ids:
                    raise ValueError(f"Dangling dependency: Step '{s.step_id}' depends on unknown step '{dep}'.")

        # 2. Strict Cycle Detection — Never fall back silently to natural order (task.md §6 item 2)
        step_map: dict[str, list[PlanStep]] = {}
        for s in step_list:
            step_map.setdefault(s.step_id, []).append(s)

        visiting: set[str] = set()
        visited: set[str] = set()
        ordered_ids: list[str] = []

        def dfs(sid: str) -> None:
            if sid in visited:
                return
            if sid in visiting:
                raise ValueError(f"Dependency cycle detected in plan involving step '{sid}'.")
            visiting.add(sid)
            for s in step_map[sid]:
                deps = getattr(s, "dependencies", []) or getattr(s, "depends_on", []) or []
                for dep in deps:
                    dfs(dep)
            visiting.remove(sid)
            visited.add(sid)
            ordered_ids.append(sid)

        for s in step_list:
            dfs(s.step_id)

        ordered_steps: list[PlanStep] = []
        for sid in ordered_ids:
            for s in step_map[sid]:
                if s not in ordered_steps:
                    ordered_steps.append(s)

        for s in step_list:
            if s not in ordered_steps:
                ordered_steps.append(s)

        return ordered_steps

    def execute_plan(
        self,
        task_id: str,
        plan: StructuredPlan | Sequence[PlanStep] | Sequence[dict[str, Any]] | Any,
        *,
        step_payloads: Mapping[str, Any] | None = None,
        repository_id: str | None = None,
        approvals: Sequence[Any] | None = None,
        task_intent: Any = None,
        user_id: str | None = None,
    ) -> AgentExecutionResult:
        """Execute an approved plan inside the task's isolated workspace sandbox."""
        prev_user_id = getattr(self._local, "user_id", None)
        if user_id:
            self._local.user_id = str(user_id)
            self._task_user_ids[str(task_id)] = str(user_id)
        try:
            return self._execute_plan_inner(
                task_id=task_id,
                plan=plan,
                step_payloads=step_payloads,
                repository_id=repository_id,
                approvals=approvals,
                task_intent=task_intent,
            )
        finally:
            self._local.user_id = prev_user_id
            if user_id:
                self._task_user_ids.pop(str(task_id), None)

    def _execute_plan_inner(
        self,
        task_id: str,
        plan: StructuredPlan | Sequence[PlanStep] | Sequence[dict[str, Any]] | Any,
        *,
        step_payloads: Mapping[str, Any] | None = None,
        repository_id: str | None = None,
        approvals: Sequence[Any] | None = None,
        task_intent: Any = None,
    ) -> AgentExecutionResult:
        start_time = datetime.now(UTC)
        meta = self.workspace_manager.get_workspace(task_id)
        if not meta:
            raise WorkspaceError(f"Workspace not found for task '{task_id}'. Cannot execute plan.")

        # Ensure workspace is IN_USE (or transition from READY/STOPPED)
        if meta.status != WorkspaceStatus.IN_USE:
            if meta.status in (WorkspaceStatus.READY, WorkspaceStatus.STOPPED):
                self.workspace_manager.transition_state(task_id, WorkspaceStatus.IN_USE)
            else:
                raise WorkspaceStateError(
                    f"Workspace is in state '{meta.status.value}', cannot execute plan. Expected IN_USE or READY."
                )

        # Extract steps
        raw_steps: list[PlanStep] = []
        if hasattr(plan, "steps"):
            for item in plan.steps:
                if isinstance(item, PlanStep):
                    raw_steps.append(item)
                elif isinstance(item, dict):
                    raw_steps.append(PlanStep.model_validate(item))
        elif isinstance(plan, Sequence):
            for item in plan:
                if isinstance(item, PlanStep):
                    raw_steps.append(item)
                elif isinstance(item, dict):
                    raw_steps.append(PlanStep.model_validate({
                        **item,
                        "step_id": str(item.get("step_id", f"step-{len(raw_steps)+1}")),
                        "action_type": item.get("action_type") or item.get("step_type", "edit"),
                    }))
        else:
            raise ValueError(f"Unsupported plan format: {type(plan)}")

        ordered_steps = self._resolve_step_dependencies(raw_steps)
        loop_detector = LoopDetector(max_cycle_repetitions=self.max_cycle_repetitions)

        step_records: list[StepExecutionRecord] = []
        payload_map = step_payloads or {}
        iteration_count = 0

        self.workspace_manager.record_timeline_event(
            task_id=task_id,
            event_type=WorkspaceExecutionEventType.EXECUTION_STARTED,
            message=f"Starting plan execution ({len(ordered_steps)} steps scheduled).",
            payload={"step_count": len(ordered_steps)},
        )

        for step in ordered_steps:
            iteration_count += 1
            if iteration_count > self.max_iterations:
                msg = f"Maximum execution iterations ({self.max_iterations}) exceeded."
                logger.error("max_iterations_exceeded", extra={"task_id": task_id, "iterations": iteration_count})
                return AgentExecutionResult(
                    task_id=task_id,
                    status=StepExecutionStatus.FAILED,
                    steps_executed=step_records,
                    total_iterations=iteration_count,
                    total_duration_ms=(datetime.now(UTC) - start_time).total_seconds() * 1000,
                    error_message=msg,
                )

            step_id = step.step_id
            action_type = str(getattr(step, "action_type", None) or getattr(step, "step_type", "edit")).lower()
            expected_files = list(getattr(step, "expected_files", []) or getattr(step, "target_files", []) or [])
            step_input = dict(payload_map.get(step_id, {}) or {})

            # 1. Anti-Cyclic Loop Check
            fingerprint = loop_detector.fingerprint_action(
                step_id=step_id,
                action_type=action_type,
                target_files=expected_files,
                content_or_args=step_input,
            )
            is_loop, cycle_len = loop_detector.record_and_check(fingerprint)
            if is_loop:
                error_msg = (
                    f"Repetitive execution cycle detected (cycle length: {cycle_len}). "
                    f"Agent execution halted at step '{step_id}' to prevent infinite looping."
                )
                logger.error("loop_detected_abort", extra={"task_id": task_id, "step_id": step_id, "cycle_len": cycle_len})
                self.workspace_manager.record_timeline_event(
                    task_id=task_id,
                    event_type=WorkspaceExecutionEventType.EXECUTION_FAILED,
                    message=error_msg,
                    payload={"step_id": step_id, "cycle_length": cycle_len},
                )
                step_records.append(
                    StepExecutionRecord(
                        step_id=step_id,
                        action_type=action_type,
                        status=StepExecutionStatus.LOOP_DETECTED,
                        target_files=expected_files,
                        error_message=error_msg,
                        completed_at=datetime.now(UTC).isoformat(),
                    )
                )
                return AgentExecutionResult(
                    task_id=task_id,
                    status=StepExecutionStatus.LOOP_DETECTED,
                    steps_executed=step_records,
                    loop_detected=True,
                    cycle_detected=True,
                    cycle_length=cycle_len,
                    total_iterations=iteration_count,
                    total_duration_ms=(datetime.now(UTC) - start_time).total_seconds() * 1000,
                    error_message=error_msg,
                )

            # 2. Execute Step
            step_record = self._execute_single_step(
                task_id=task_id,
                step=step,
                step_input=step_input,
                repository_id=repository_id,
                approvals=approvals,
                task_intent=task_intent,
            )
            step_records.append(step_record)

            if step_record.status == StepExecutionStatus.FAILED:
                # Halt execution sequence on failure
                return AgentExecutionResult(
                    task_id=task_id,
                    status=StepExecutionStatus.FAILED,
                    steps_executed=step_records,
                    total_iterations=iteration_count,
                    total_duration_ms=(datetime.now(UTC) - start_time).total_seconds() * 1000,
                    error_message=step_record.error_message,
                )

        total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
        self.workspace_manager.record_timeline_event(
            task_id=task_id,
            event_type=WorkspaceExecutionEventType.TOOL_INVOCATION,
            message=f"Plan execution completed successfully across {len(step_records)} steps in {total_ms:.1f}ms.",
            payload={"step_count": len(step_records), "duration_ms": total_ms},
        )

        return AgentExecutionResult(
            task_id=task_id,
            status=StepExecutionStatus.COMPLETED,
            steps_executed=step_records,
            total_iterations=iteration_count,
            total_duration_ms=total_ms,
        )

    def _execute_single_step(
        self,
        task_id: str,
        step: PlanStep,
        step_input: Mapping[str, Any],
        repository_id: str | None = None,
        approvals: Sequence[Any] | None = None,
        task_intent: Any = None,
    ) -> StepExecutionRecord:
        """Execute a single plan step dispatching to WorkspaceManager operations."""
        step_id = step.step_id
        action_type = str(getattr(step, "action_type", None) or getattr(step, "step_type", "edit")).lower()
        expected_files = list(getattr(step, "expected_files", []) or getattr(step, "target_files", []) or [])
        assigned_agent = self.dispatcher.dispatch_for_step(
            action_type=action_type,
            expected_files=expected_files,
            task_intent=task_intent,
        )
        role_guidance = assigned_agent.format_prompt_guidance()
        synth_task_context = {
            "specialized_agent": assigned_agent.role.value,
            "specialized_agent_name": assigned_agent.name,
            "role_guidance": role_guidance,
        }
        step_prov_ids = list(getattr(step, "provenance_ids", []) or [])
        if getattr(step, "provenance", None) and getattr(step.provenance, "provenance_id", None):
            step_prov_ids.append(step.provenance.provenance_id)
        step_start = datetime.now(UTC)

        self.workspace_manager.record_timeline_event(
            task_id=task_id,
            event_type=WorkspaceExecutionEventType.TOOL_INVOCATION,
            message=f"Starting step '{step_id}' [{assigned_agent.role.value}]: {action_type} on {expected_files}",
            payload={
                "step_id": step_id,
                "action_type": action_type,
                "files": expected_files,
                "agent_role": assigned_agent.role.value,
            },
        )

        record = StepExecutionRecord(
            step_id=step_id,
            action_type=action_type,
            status=StepExecutionStatus.RUNNING,
            target_files=expected_files,
            started_at=step_start.isoformat(),
            agent_role=assigned_agent.role.value,
        )

        try:
            # Guard against forbidden credential/env files across all specialized roles
            for target_file in expected_files:
                validate_repo_relative_path(target_file)
                if assigned_agent.is_forbidden_file(target_file):
                    record.failure_category = "POLICY_DENIED"
                    raise WorkspaceError(
                        f"Forbidden target file '{target_file}' blocked by {assigned_agent.name} ({assigned_agent.role.value})."
                    )

            # Policy enforcement: evaluate taint and execution capability
            eval_res = self.policy_engine.evaluate_step(
                step=step,
                task_id=task_id,
                repository_id=repository_id,
                step_input=dict(step_input),
                approvals=list(approvals or []),
            )
            if not eval_res.is_allowed:
                record.status = StepExecutionStatus.FAILED
                record.failure_category = (
                    "POLICY_DENIED" if eval_res.decision == PolicyDecision.DENY else "APPROVAL_REQUIRED"
                )
                err_msg = f"Policy violation on step '{step_id}': {eval_res.reason}"
                record.error_message = err_msg
                self.workspace_manager.record_timeline_event(
                    task_id=task_id,
                    event_type=WorkspaceExecutionEventType.EXECUTION_FAILED,
                    message=err_msg,
                    payload={
                        "step_id": step_id,
                        "decision": eval_res.decision.value,
                        "reason": eval_res.reason,
                    },
                )
                raise WorkspaceError(err_msg)

            # Validate repo-relative paths
            for target_file in expected_files:
                validate_repo_relative_path(target_file)

            output: Any = None
            if action_type == "patch" or ("target_content" in step_input and "replacement_content" in step_input):
                if "target_content" in step_input and "replacement_content" in step_input:
                    target_content = str(step_input.get("target_content", ""))
                    replacement_content = str(step_input.get("replacement_content", ""))
                    patched_files: dict[str, int] = {}
                    for target_file in expected_files:
                        if self._should_use_router("patch_file"):
                            t_res = self._route_tool(
                                task_id=task_id,
                                tool_name="patch_file",
                                arguments={
                                    "file_path": target_file,
                                    "target_content": target_content,
                                    "replacement_content": replacement_content,
                                },
                                repository_id=repository_id,
                                approvals=approvals,
                                provenance_ids=step_prov_ids,
                            )
                            if not t_res.success:
                                raise WorkspaceError(f"Patch step '{step_id}' failed on '{target_file}': {t_res.error}")
                            out_dict = t_res.output if isinstance(t_res.output, dict) else {}
                            patched_files[target_file] = int(out_dict.get("occurrences_replaced", 1))
                        else:
                            res = self.workspace_manager.patch_file(
                                task_id=task_id,
                                file_path=target_file,
                                target_content=target_content,
                                replacement_content=replacement_content,
                            )
                            if hasattr(res, "success") and not res.success:
                                raise WorkspaceError(f"Patch step '{step_id}' failed on '{target_file}': {res.error}")
                            patched_files[target_file] = getattr(res, "occurrences_replaced", 1)
                    output = {"patched_files": patched_files}
                elif self.edit_synthesizer is not None:
                    synth_res = self.edit_synthesizer.synthesize_sync(
                        task_id=task_id,
                        step=step,
                        workspace_manager=self.workspace_manager,
                        allowed_files=expected_files,
                        task_context=synth_task_context,
                    )
                    record.synthesis_attempts = synth_res.attempts
                    record.patch_hashes = synth_res.patch_hashes
                    record.validation_status = synth_res.status
                    record.changed_files = synth_res.changed_files
                    if synth_res.status != "VALIDATED":
                        record.failure_category = "SYNTHESIS_ERROR"
                        raise WorkspaceError(synth_res.error_message or f"Autonomous synthesis failed for step '{step_id}'.")
                    output = {
                        "synthesized_edits": len(synth_res.edits),
                        "changed_files": synth_res.changed_files,
                        "explanation": synth_res.explanation,
                    }
                else:
                    raise WorkspaceError(
                        f"Patch step '{step_id}' failed: target_content and replacement_content required."
                    )

            elif (
                action_type in (
                    "edit",
                    "create",
                    "write",
                    "modify",
                    "refactor",
                    "add",
                    "add_file",
                    "create_file",
                    "new_file",
                    "implement",
                    "update",
                    "setup",
                    "patch_file",
                    "code",
                    "add_test",
                    "create_test",
                    "write_test",
                    "modify_file",
                    "edit_file",
                    "update_file",
                    "write_file",
                )
                or any(action_type.startswith(p) for p in ("edit", "create", "write", "modify", "add", "update", "patch", "implement", "refactor", "code"))
            ):
                content = step_input.get("content")
                if content is not None:
                    for target_file in expected_files:
                        if self._should_use_router("write_file"):
                            t_res = self._route_tool(
                                task_id=task_id,
                                tool_name="write_file",
                                arguments={
                                    "file_path": target_file,
                                    "content": content,
                                    "create_parents": True,
                                },
                                repository_id=repository_id,
                                approvals=approvals,
                                provenance_ids=step_prov_ids,
                            )
                            if not t_res.success:
                                raise WorkspaceError(t_res.error or f"Failed to write '{target_file}'.")
                            out_dict = t_res.output if isinstance(t_res.output, dict) else {}
                            output = {"written_bytes": int(out_dict.get("bytes_written", len(content)))}
                        else:
                            res = self.workspace_manager.write_file(
                                task_id=task_id,
                                file_path=target_file,
                                content=content,
                                create_parents=True,
                            )
                            if not res.success:
                                raise WorkspaceError(res.error or f"Failed to write '{target_file}'.")
                            output = {"written_bytes": getattr(res, "bytes_written", len(content))}
                elif self.edit_synthesizer is not None:
                    synth_res = self.edit_synthesizer.synthesize_sync(
                        task_id=task_id,
                        step=step,
                        workspace_manager=self.workspace_manager,
                        allowed_files=expected_files,
                        task_context=synth_task_context,
                    )
                    record.synthesis_attempts = synth_res.attempts
                    record.patch_hashes = synth_res.patch_hashes
                    record.validation_status = synth_res.status
                    record.changed_files = synth_res.changed_files
                    if synth_res.status != "VALIDATED":
                        record.failure_category = "SYNTHESIS_ERROR"
                        raise WorkspaceError(synth_res.error_message or f"Autonomous synthesis failed for step '{step_id}'.")
                    output = {
                        "synthesized_edits": len(synth_res.edits),
                        "changed_files": synth_res.changed_files,
                        "explanation": synth_res.explanation,
                    }
                else:
                    raise WorkspaceError(
                        f"Modification step '{step_id}' ({action_type}) failed: No content payload provided. "
                        "Placeholder synthetic writes are prohibited."
                    )

            elif action_type in ("delete", "remove", "rm", "unlink", "delete_file", "remove_file"):
                deleted_files: list[str] = []
                for target_file in expected_files:
                    if self._should_use_router("delete_file"):
                        t_res = self._route_tool(
                            task_id=task_id,
                            tool_name="delete_file",
                            arguments={"file_path": target_file},
                            repository_id=repository_id,
                            approvals=approvals,
                            provenance_ids=step_prov_ids,
                        )
                        out_dict = t_res.output if isinstance(t_res.output, dict) else {}
                        if not t_res.success or not out_dict.get("deleted", t_res.success):
                            raise WorkspaceError(t_res.error or f"No file was deleted at '{target_file}'.")
                    elif not self.workspace_manager.delete_file(task_id=task_id, file_path=target_file, safe_check=True):
                        raise WorkspaceError(f"No file was deleted at '{target_file}'.")
                    deleted_files.append(target_file)
                output = {"deleted_files": deleted_files}

            elif action_type in ("inspect", "read", "view", "browse", "check", "examine", "search", "find", "analyze", "explore"):
                read_outputs: dict[str, str] = {}
                for target_file in expected_files:
                    try:
                        if self._should_use_router("read_file"):
                            t_res = self._route_tool(
                                task_id=task_id,
                                tool_name="read_file",
                                arguments={"file_path": target_file},
                                repository_id=repository_id,
                                approvals=approvals,
                                provenance_ids=step_prov_ids,
                            )
                            if not t_res.success:
                                err = t_res.error or "read failed"
                                if "not found" in str(err).lower() or "does not exist" in str(err).lower():
                                    read_outputs[target_file] = f"[FILE_NOT_YET_CREATED: {target_file}]"
                                else:
                                    raise WorkspaceError(f"Inspection step '{step_id}' failed reading '{target_file}': {err}")
                            else:
                                read_outputs[target_file] = str(t_res.output or "")
                        else:
                            res = self.workspace_manager.read_file(task_id=task_id, file_path=target_file)
                            if hasattr(res, "success") and not res.success:
                                err = getattr(res, "error", None) or getattr(res, "error_message", None) or "read failed"
                                if "not found" in str(err).lower() or "does not exist" in str(err).lower():
                                    read_outputs[target_file] = f"[FILE_NOT_YET_CREATED: {target_file}]"
                                else:
                                    raise WorkspaceError(f"Inspection step '{step_id}' failed reading '{target_file}': {err}")
                            else:
                                read_outputs[target_file] = getattr(res, "content", "") or ""
                    except WorkspaceError:
                        raise
                    except Exception as exc:
                        raise WorkspaceError(
                            f"Inspection step '{step_id}' failed reading '{target_file}': {exc}"
                        ) from exc
                output = read_outputs

            elif action_type in ("command", "test", "execute_command", "run_command", "verify", "validate", "run_test", "run_tests", "exec", "run"):
                if (action_type in ("test", "verify", "validate", "run_test", "run_tests")) and "command" not in step_input and not getattr(step, "command", None) and expected_files and not step_input.get("run_command", False):
                    written_tests: list[str] = []
                    for target_file in expected_files:
                        content = step_input.get("content")
                        if content is not None:
                            if self._should_use_router("write_file"):
                                t_res = self._route_tool(
                                    task_id=task_id,
                                    tool_name="write_file",
                                    arguments={
                                        "file_path": target_file,
                                        "content": content,
                                        "create_parents": True,
                                    },
                                    repository_id=repository_id,
                                    approvals=approvals,
                                    provenance_ids=step_prov_ids,
                                )
                                if not t_res.success:
                                    raise WorkspaceError(t_res.error or f"Failed writing test '{target_file}'.")
                            else:
                                self.workspace_manager.write_file(
                                    task_id=task_id,
                                    file_path=target_file,
                                    content=content,
                                    create_parents=True,
                                )
                            written_tests.append(target_file)
                    output = {"status": "test_step_prepared", "files": expected_files, "written": written_tests, "exit_code": 0}
                elif (action_type in ("verify", "validate")) and not step_input.get("command") and not getattr(step, "command", None):
                    # Verification step without an explicit shell command:
                    # Validate that expected files exist and are readable in workspace
                    verified_files: list[str] = []
                    for target_file in expected_files:
                        if self._should_use_router("read_file"):
                            t_res = self._route_tool(
                                task_id=task_id,
                                tool_name="read_file",
                                arguments={"file_path": target_file},
                                repository_id=repository_id,
                                approvals=approvals,
                                provenance_ids=step_prov_ids,
                            )
                            if not t_res.success:
                                raise WorkspaceError(f"Verification step failed: could not read {target_file}")
                        else:
                            read_res = self.workspace_manager.read_file(task_id=task_id, file_path=target_file)
                            if not getattr(read_res, "success", True):
                                raise WorkspaceError(f"Verification step failed: could not read {target_file}")
                        verified_files.append(target_file)
                    output = {"status": "verification_passed", "verified_files": verified_files, "exit_code": 0}
                else:
                    explicit_cmd = step_input.get("command") or getattr(step, "command", None)
                    if explicit_cmd:
                        args = list(step_input.get("args") or [])
                        if self._should_use_router("execute_command"):
                            t_res = self._route_tool(
                                task_id=task_id,
                                tool_name="execute_command",
                                arguments={"command": explicit_cmd, "arguments": args},
                                repository_id=repository_id,
                                approvals=approvals,
                                provenance_ids=step_prov_ids,
                            )
                            out_dict = t_res.output if isinstance(t_res.output, dict) else {}
                            if not t_res.success and "exit_code" not in out_dict:
                                raise WorkspaceError(t_res.error or f"Command '{explicit_cmd}' rejected.")
                            exit_code = int(out_dict.get("exit_code", 0 if t_res.success else 1))
                            stdout_val = out_dict.get("stdout", "")
                            stderr_val = out_dict.get("stderr", "") or (t_res.error or "")
                        else:
                            req = WorkspaceCommandRequest(task_id=task_id, command=explicit_cmd, arguments=args)
                            res = self.workspace_manager.execute_command(req)
                            exit_code = res.exit_code
                            stdout_val = res.stdout
                            stderr_val = res.stderr
                        output = {
                            "exit_code": exit_code,
                            "stdout": stdout_val,
                            "stderr": stderr_val,
                            "test_status": (
                                "PASSED" if exit_code == 0
                                else ("NO_TESTS_COLLECTED" if exit_code == 5 else "FAILED")
                            ),
                        }
                        if exit_code == 5:
                            raise WorkspaceError(
                                f"Command '{explicit_cmd}' collected no tests (exit code 5). "
                                "Empty test discovery (NO_TESTS_COLLECTED) does not constitute passing test validation."
                            )
                        if exit_code != 0:
                            raise WorkspaceError(f"Command '{explicit_cmd}' failed with exit code {exit_code}: {stderr_val}")
                    else:
                        # Autonomous test execution step without explicit command payload:
                        # Delegate to workspace test runner to detect and execute project framework safely
                        if self._should_use_router("run_tests"):
                            t_res = self._route_tool(
                                task_id=task_id,
                                tool_name="run_tests",
                                arguments={"timeout_seconds": 60},
                                repository_id=repository_id,
                                approvals=approvals,
                                provenance_ids=step_prov_ids,
                            )
                            out_dict = t_res.output if isinstance(t_res.output, dict) else {}
                            status_val = out_dict.get("status", TestOutcomeStatus.PASSED.value if t_res.success else "FAILED")
                            passed_count = int(out_dict.get("passed_count", 0))
                            total_count = int(out_dict.get("total_count", 0))
                            err_val = t_res.error
                        else:
                            test_req = WorkspaceTestExecutionRequest(
                                task_id=task_id,
                                timeout_seconds=60,
                            )
                            test_res = self.workspace_manager.run_tests(test_req)
                            status_val = test_res.status.value
                            passed_count = test_res.passed_count
                            total_count = test_res.total_count
                            err_val = test_res.error
                        if status_val == TestOutcomeStatus.PASSED.value and passed_count > 0:
                            output = {
                                "status": "tests_completed",
                                "test_outcome": status_val,
                                "passed": passed_count,
                                "total": total_count,
                                "exit_code": 0,
                            }
                        elif status_val in (TestOutcomeStatus.UNSUPPORTED_FRAMEWORK.value, TestOutcomeStatus.AMBIGUOUS.value) or (err_val and "NO_CONFIG_FOUND" in str(err_val)):
                            output = {
                                "status": "tests_skipped",
                                "reason": err_val or f"Test configuration status: {status_val}",
                                "exit_code": 0,
                            }
                        else:
                            raise WorkspaceError(
                                f"Autonomous test execution failed: {err_val or status_val}"
                            )

            else:
                raise WorkspaceError(
                    f"Unknown or unsupported action_type '{action_type}' for step '{step_id}'. Failing closed."
                )

            # Post-Step Verification Engine (task.md §6 item 3)
            file_contents: dict[str, str] = {}
            for target_file in expected_files:
                try:
                    r_res = self.workspace_manager.read_file(task_id=task_id, file_path=target_file)
                    cnt = getattr(r_res, "content", None)
                    if getattr(r_res, "success", True) and isinstance(cnt, (str, bytes)):
                        file_contents[target_file] = str(cnt)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("verifier_file_read_error", extra={"error": str(exc), "file": target_file})

            v_outcome = self.execution_verifier.verify_step_execution(
                task_id=task_id,
                step=step,
                step_output=output,
                modified_files=(
                    expected_files
                    if (
                        action_type in (
                            "edit", "create", "write", "modify", "patch", "refactor",
                            "add_test", "create_test", "write_test", "modify_file",
                            "edit_file", "update_file", "add_file", "create_file",
                            "new_file", "implement", "update", "setup", "patch_file",
                            "code", "write_file",
                        )
                        or any(action_type.startswith(p) for p in ("edit", "create", "write", "modify", "add", "update", "patch", "implement", "refactor", "code"))
                    )
                    else []
                ),
                file_contents=file_contents,
                forbidden_files=self.forbidden_files,
            )

            if not v_outcome.is_verified:
                raise WorkspaceError(
                    f"Post-step verification failed for step '{step_id}': {v_outcome.failure_reason}"
                )

            record.status = StepExecutionStatus.COMPLETED
            record.output = output
            record.verification_outcome = v_outcome
            record.completed_at = datetime.now(UTC).isoformat()
            record.duration_ms = (datetime.now(UTC) - step_start).total_seconds() * 1000

            self.workspace_manager.record_timeline_event(
                task_id=task_id,
                event_type=WorkspaceExecutionEventType.TOOL_INVOCATION,
                message=f"Step '{step_id}' completed successfully in {record.duration_ms:.1f}ms.",
                payload={"step_id": step_id, "duration_ms": record.duration_ms},
            )

        except Exception as exc:  # noqa: BLE001
            err_msg = redact(str(exc))
            record.status = StepExecutionStatus.FAILED
            record.error_message = err_msg
            record.completed_at = datetime.now(UTC).isoformat()
            record.duration_ms = (datetime.now(UTC) - step_start).total_seconds() * 1000

            self.workspace_manager.record_timeline_event(
                task_id=task_id,
                event_type=WorkspaceExecutionEventType.EXECUTION_FAILED,
                message=f"Step '{step_id}' failed: {err_msg}",
                payload={"step_id": step_id, "error": err_msg},
            )

        return record
