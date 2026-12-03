"""Durable Autonomous Task Workflow Execution Subsystem.

Integrates DBOS durable workflows and multi-step recovery for autonomous task execution:
1. VALIDATE_APPROVAL: Verifies human plan approval (ADR-010) and base revision consistency.
2. INITIALIZE_WORKSPACE: Sets up isolated workspace sandbox (READY -> IN_USE).
3. EXECUTE_PLAN_AND_SYNTHESIZE: Runs plan steps via AgentExecutionLoop and EditSynthesizer.
4. VALIDATE_PLAN_BOUND_DIFF: Verifies that modified files strictly match approved expected files.
5. RUN_TESTS_AND_REPAIR: Executes restricted tests and bounded self-repair (max 3 attempts).
6. RUN_INDEPENDENT_VERIFICATION: Multi-dimensional verification (Diff, Security, AST, AI Review).
7. PUBLISH_DRAFT_PR: Commits, pushes, and creates GitHub Draft PR if publication is authorized.
8. COMPLETE_WORKFLOW: Finalizes execution telemetry and emits completion events.
"""

from __future__ import annotations

import functools
import json
import logging
import threading
import uuid
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app.core.database import SessionLocal
from app.core.redis import get_redis
from app.core.secret_redaction import redact
from app.repositories.task_repository import TaskRepository
from app.services.task_execution_orchestrator import (
    get_task_execution_orchestrator,
)
from sandbox.diff_verifier import WorkspaceDiffVerifier
from sandbox.exceptions import WorkspaceError
from ai.workflows.workflow_models import (
    AutonomousWorkflowInput,
    AutonomousWorkflowResult,
    AutonomousWorkflowStatus,
    WorkflowStepRecord,
)

try:
    from dbos import DBOS, WorkflowStatus
    import dbos._reg as dbosreg
    HAS_DBOS = True
except ImportError:
    DBOS = None  # type: ignore
    WorkflowStatus = None  # type: ignore
    dbosreg = None
    HAS_DBOS = False


def dbos_workflow(*dargs, **dkwargs):
    """Workflow decorator that delegates to DBOS when initialized, or executes natively."""
    def decorator(fn):
        if HAS_DBOS and DBOS is not None:
            wrapped = DBOS.workflow(*dargs, **dkwargs)(fn)
            @functools.wraps(fn)
            def runner(*args, **kwargs):
                if getattr(dbosreg, "dbos", None) is not None:
                    return wrapped(*args, **kwargs)
                return fn(*args, **kwargs)
            return runner
        return fn
    return decorator


def dbos_step(*dargs, **dkwargs):
    """Step decorator that delegates to DBOS when initialized, or executes natively."""
    def decorator(fn):
        if HAS_DBOS and DBOS is not None:
            wrapped = DBOS.step(*dargs, **dkwargs)(fn)
            @functools.wraps(fn)
            def runner(*args, **kwargs):
                if getattr(dbosreg, "dbos", None) is not None:
                    return wrapped(*args, **kwargs)
                return fn(*args, **kwargs)
            return runner
        return fn
    return decorator

def _detect_durability_mode() -> str:
    """Disclose whether workflow execution is backed by DBOS durable execution or native transient thread."""
    if HAS_DBOS and DBOS is not None and getattr(dbosreg, "dbos", None) is not None:
        return "DBOS_DURABLE"
    return "NATIVE_TRANSIENT"


logger = logging.getLogger(__name__)

MAX_WORKFLOW_CACHE = 500
_TERMINAL_WORKFLOW_STATUSES = frozenset({
    AutonomousWorkflowStatus.COMPLETED,
    AutonomousWorkflowStatus.FAILED,
    AutonomousWorkflowStatus.CANCELLED,
})

# Bounded in-memory workflow registry for fast status queries and duplicate prevention
_active_workflows: OrderedDict[str, AutonomousWorkflowResult] = OrderedDict()
_task_to_workflow: OrderedDict[str, str] = OrderedDict()
_registry_lock = threading.RLock()


_WORKFLOW_STATE_TTL_SECONDS = 86400
_WORKFLOW_STATE_KEY_PREFIX = "task_workflow:state:"
_WORKFLOW_BY_ID_KEY_PREFIX = "task_workflow:by_id:"
_WORKFLOW_CANCEL_KEY_PREFIX = "task_workflow:cancel:"


def request_workflow_cancellation(task_id: str) -> None:
    """Signal cross-process cancellation for an active autonomous task workflow."""
    try:
        r = get_redis()
        if r is not None:
            key = f"{_WORKFLOW_CANCEL_KEY_PREFIX}{task_id}"
            if hasattr(r, "setex"):
                r.setex(key, _WORKFLOW_STATE_TTL_SECONDS, "1")
            elif hasattr(r, "set"):
                r.set(key, "1", ex=_WORKFLOW_STATE_TTL_SECONDS)
    except Exception as exc:
        logger.debug("workflow_cancel_redis_signal_skipped: %s", exc)


def is_workflow_cancelled(task_id: str) -> bool:
    """Return True if cancellation was requested via Redis or persisted on AgentTask."""
    try:
        r = get_redis()
        if r is not None and hasattr(r, "get") and r.get(f"{_WORKFLOW_CANCEL_KEY_PREFIX}{task_id}"):
            return True
    except Exception as exc:
        logger.debug("workflow_cancel_redis_check_skipped: %s", exc)
    try:
        from app.models.task import AgentTask, TaskStatus

        with SessionLocal() as db:
            task = db.get(AgentTask, UUID(str(task_id)))
            if task is not None and getattr(task.status, "value", task.status) == TaskStatus.CANCELLED.value:
                return True
    except Exception as exc:
        logger.debug("workflow_cancel_db_check_skipped: %s", exc)
    return False


class _WorkflowCancelledError(Exception):
    """Internal signal raised when an active workflow is cancelled mid-execution."""


def _persist_workflow_state_to_redis(result: AutonomousWorkflowResult) -> None:
    """Best-effort cross-process workflow progress persistence in Redis."""
    try:
        r = get_redis()
        if r is None:
            return
        payload = json.dumps(result.model_dump(mode="json"), default=str)
        task_key = f"{_WORKFLOW_STATE_KEY_PREFIX}{result.task_id}"
        id_key = f"{_WORKFLOW_BY_ID_KEY_PREFIX}{result.workflow_id}"
        if hasattr(r, "setex"):
            r.setex(task_key, _WORKFLOW_STATE_TTL_SECONDS, payload)
            r.setex(id_key, _WORKFLOW_STATE_TTL_SECONDS, payload)
        elif hasattr(r, "set"):
            r.set(task_key, payload, ex=_WORKFLOW_STATE_TTL_SECONDS)
            r.set(id_key, payload, ex=_WORKFLOW_STATE_TTL_SECONDS)
    except Exception as exc:
        logger.debug("workflow_state_redis_persist_skipped: %s", exc)


def _load_workflow_state_from_redis(key: str) -> AutonomousWorkflowResult | None:
    """Best-effort lookup of cross-process workflow state from Redis."""
    try:
        r = get_redis()
        if r is None or not hasattr(r, "get"):
            return None
        raw = r.get(key)
        if not raw:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        if not isinstance(raw, str):
            return None
        return AutonomousWorkflowResult.model_validate_json(raw)
    except Exception as exc:
        logger.debug("workflow_state_redis_load_skipped: %s", exc)
        return None


def _store_workflow_result(
    result: AutonomousWorkflowResult,
    max_entries: int = MAX_WORKFLOW_CACHE,
) -> None:
    """Insert/update workflow result in bounded OrderedDicts, evicting terminal entries first."""
    limit = max(1, int(max_entries))
    with _registry_lock:
        _active_workflows[result.workflow_id] = result
        _active_workflows.move_to_end(result.workflow_id)
        _task_to_workflow[result.task_id] = result.workflow_id
        _task_to_workflow.move_to_end(result.task_id)

        while len(_active_workflows) > limit:
            evict_id = next(
                (wid for wid, wf in _active_workflows.items() if wf.status in _TERMINAL_WORKFLOW_STATUSES),
                None,
            )
            if evict_id is None:
                evict_id = next(iter(_active_workflows))
            evicted = _active_workflows.pop(evict_id, None)
            if evicted is not None and _task_to_workflow.get(evicted.task_id) == evict_id:
                _task_to_workflow.pop(evicted.task_id, None)

        while len(_task_to_workflow) > limit:
            _task_to_workflow.popitem(last=False)


# ---------------------------------------------------------------------------
# Progress Event Publishing
# ---------------------------------------------------------------------------

def publish_workflow_event(
    task_id: str,
    workflow_id: str,
    event_type: str,
    message: str,
    payload: dict[str, Any] | None = None,
    user_id: str | None = None,
) -> None:
    """Publish a real-time event to the Redis 'platform_events' channel and SSE stream broker."""
    try:
        r = get_redis()
        event_dict = {
            "type": event_type,
            "user_id": user_id,
            "data": {
                "task_id": task_id,
                "workflow_id": workflow_id,
                "message": redact(message),
                "timestamp": datetime.now(UTC).isoformat(),
                **(payload or {}),
            },
        }
        r.publish("platform_events", json.dumps(event_dict))
    except Exception as exc:
        logger.debug("publish_workflow_event_failed: %s", exc)

    try:
        from app.services.sse_redis_streams import emit_sse_event_nonblocking, publish_task_status_event

        status_val = (payload or {}).get("status") or event_type
        emit_sse_event_nonblocking(
            publish_task_status_event(
                user_id=user_id or "system",
                task_id=task_id,
                status=str(status_val),
                workflow_id=workflow_id,
                current_step=(payload or {}).get("current_step"),
                message=redact(message),
            )
        )
    except Exception as exc:
        logger.debug("publish_task_status_sse_failed: %s", exc)


# ---------------------------------------------------------------------------
# Durable Workflow Step Functions
# ---------------------------------------------------------------------------

@dbos_step()
def step_validate_approval(task_id: str, actor_id: str | None, plan_version: int | None) -> dict[str, Any]:
    """Step 1: Validate task approval status and plan version."""
    with SessionLocal() as db:
        repo = TaskRepository(db)
        task = repo.get(UUID(task_id))
        if not task:
            raise ValueError(f"Task '{task_id}' not found.")

        # Ensure task has an approved plan
        plan = repo.verify_execution_approval_gate(task)

        if plan_version is not None and plan.plan_version != plan_version:
            raise ValueError(f"Plan version mismatch: expected {plan_version}, found {plan.plan_version}.")

        return {
            "task_id": str(task.id),
            "status": task.status,
            "plan_version": plan.plan_version,
            "expected_files": getattr(plan, "expected_files", []) or [],
        }


@dbos_step()
def step_initialize_workspace(task_id: str) -> dict[str, Any]:
    """Step 2: Initialize workspace sandbox and transition state to IN_USE."""
    orchestrator = get_task_execution_orchestrator()
    with SessionLocal() as db:
        repo = TaskRepository(db)
        task = repo.get(UUID(task_id))
        if not task:
            raise ValueError(f"Task '{task_id}' not found.")

        orchestrator.ensure_workspace_loaded(task, repo)
        meta = orchestrator.workspace_manager.get_workspace(task_id)
        return {
            "task_id": task_id,
            "workspace_path": meta.workspace_path if meta else "",
            "workspace_status": meta.status.value if meta else "",
        }


@dbos_step()
def step_execute_plan_and_synthesize(
    task_id: str,
    step_payloads: dict[str, Any] | None,
    actor_id: str | None,
) -> dict[str, Any]:
    """Step 3: Execute approved plan steps with AgentExecutionLoop & EditSynthesizer."""
    orchestrator = get_task_execution_orchestrator()
    actor_uuid = UUID(actor_id) if actor_id else None

    with SessionLocal() as db:
        repo = TaskRepository(db)
        task = repo.get(UUID(task_id))
        if not task:
            raise ValueError(f"Task '{task_id}' not found.")

        _, _, result = orchestrator.start_task_execution(
            task=task,
            task_repo=repo,
            actor_id=actor_uuid,
            dry_run=False,
            run_steps=True,
            step_payloads=step_payloads,
            run_tests_after=False,
            auto_repair=False,
        )
        orchestrator.save_task_checkpoint(task, repo, step_name="post_step_execution")

        db.commit()
        if task.status == "FAILED" or result is None:
            raise WorkspaceError(task.error_message or "Approved plan execution did not finish.")
        steps_attr = getattr(task, "executions", None)
        if steps_attr is None:
            steps_attr = getattr(task, "execution_steps", None) or []
        return {
            "task_id": task_id,
            "task_status": task.status,
            "step_count": len(steps_attr),
        }


@dbos_step()
def step_validate_plan_bound_diff(task_id: str) -> dict[str, Any]:
    """Step 4: Verify that workspace diff strictly adheres to approved plan scope."""
    orchestrator = get_task_execution_orchestrator()
    diff_verifier = WorkspaceDiffVerifier()

    with SessionLocal() as db:
        repo = TaskRepository(db)
        task = repo.get(UUID(task_id))
        if not task:
            raise ValueError(f"Task '{task_id}' not found.")

        plan = repo.get_approved_plan(task.id)
        allowed_files = list(getattr(plan, "expected_files", []) or [])

        # Extract git diff
        diff_res = orchestrator.workspace_manager.get_workspace_diff(task_id)
        if diff_res.is_empty or diff_res.error:
            raise WorkspaceError(diff_res.error or "Approved plan execution produced no code changes.")
        validation_res = diff_verifier.validate_diff(diff_res, allowed_files=allowed_files)

        if not validation_res.is_valid:
            err_msg = f"Plan-bound diff validation failed: {validation_res.blocking_findings}"
            raise WorkspaceError(err_msg)

        return {
            "is_valid": True,
            "modified_files": validation_res.modified_files,
            "unapproved_files": validation_res.unapproved_files,
        }


@dbos_step()
def step_run_tests_and_repair(
    task_id: str,
    auto_repair: bool,
    actor_id: str | None,
) -> dict[str, Any]:
    """Step 5: Run tests and perform bounded self-repair if needed."""
    orchestrator = get_task_execution_orchestrator()
    actor_uuid = UUID(actor_id) if actor_id else None

    with SessionLocal() as db:
        repo = TaskRepository(db)
        task = repo.get(UUID(task_id))
        if not task:
            raise ValueError(f"Task '{task_id}' not found.")

        test_res = orchestrator.execute_task_tests(task=task, task_repo=repo, actor_id=actor_uuid)
        repair_res = None
        if test_res.status != "PASSED" and auto_repair and test_res.is_repair_eligible:
            repair_res = orchestrator.execute_bounded_repair(
                task=task, task_repo=repo, actor_id=actor_uuid, framework=test_res.framework,
            )
            if repair_res.success:
                test_res = orchestrator.execute_task_tests(task=task, task_repo=repo, actor_id=actor_uuid)

        orchestrator.save_task_checkpoint(task, repo, step_name="post_test_and_repair")
        db.commit()

        if test_res.status != "PASSED" or test_res.passed_count == 0 or test_res.exit_code != 0:
            raise WorkspaceError(f"Workspace tests did not pass ({test_res.status.value}). See the recorded test output.")

        repair_status = None
        if repair_res is not None:
            repair_status = getattr(
                repair_res,
                "status",
                "PASSED" if getattr(repair_res, "success", False) else getattr(repair_res, "final_test_status", "FAILED"),
            )
            if hasattr(repair_status, "value"):
                repair_status = repair_status.value

        return {
            "test_status": test_res.status,
            "repair_attempted": repair_res is not None,
            "repair_status": repair_status,
        }


@dbos_step()
def step_run_independent_verification(task_id: str, actor_id: str | None) -> dict[str, Any]:
    """Step 6: Run multi-dimensional independent verification."""
    orchestrator = get_task_execution_orchestrator()
    actor_uuid = UUID(actor_id) if actor_id else None

    with SessionLocal() as db:
        repo = TaskRepository(db)
        task = repo.get(UUID(task_id))
        if not task:
            raise ValueError(f"Task '{task_id}' not found.")

        ver_schema = orchestrator.run_independent_verification(
            task=task,
            task_repo=repo,
            actor_id=actor_uuid,
            require_passing_tests=True,
        )
        orchestrator.save_task_checkpoint(
            task,
            repo,
            step_name="post_independent_verification",
            state_data={"verified_revision": ver_schema.verified_revision, "verification_status": ver_schema.status},
        )
        db.commit()

        if not ver_schema.is_eligible_for_publication or task.status != "READY_FOR_PUBLICATION":
            raise WorkspaceError("Independent verification blocked publication. See the recorded verification checks.")
        return ver_schema.model_dump(mode="json")


@dbos_step()
def step_publish_draft_pr_if_authorized(
    task_id: str,
    publication_authorized: bool,
    pr_title: str | None,
    pr_body: str | None,
    actor_id: str | None,
) -> dict[str, Any] | None:
    """Step 7: Create GitHub Draft PR if human publication authorization is granted."""
    if not publication_authorized:
        return None

    orchestrator = get_task_execution_orchestrator()
    actor_uuid = UUID(actor_id) if actor_id else None

    with SessionLocal() as db:
        repo = TaskRepository(db)
        task = repo.get(UUID(task_id))
        if not task:
            raise ValueError(f"Task '{task_id}' not found.")

        # Idempotency check: see if Draft PR already exists
        existing_pr = repo.get_pull_request(task.id)
        if existing_pr:
            return {
                "pr_id": str(existing_pr.id),
                "pr_number": existing_pr.pr_number,
                "pr_url": existing_pr.pr_url,
                "is_draft": existing_pr.is_draft,
                "title": existing_pr.title,
            }

        pr_rec = orchestrator.create_draft_pull_request(
            task=task,
            task_repo=repo,
            actor_id=actor_uuid,
            publication_authorized=True,
            title=pr_title,
            body=pr_body,
        )
        db.commit()

        return {
            "pr_id": str(pr_rec.id),
            "pr_number": pr_rec.pr_number,
            "pr_url": pr_rec.pr_url,
            "is_draft": pr_rec.is_draft,
            "title": pr_rec.title,
        }


# ---------------------------------------------------------------------------
# Main Durable Workflow
# ---------------------------------------------------------------------------

@dbos_workflow()
def run_autonomous_task_workflow(
    input_data: AutonomousWorkflowInput,
    workflow_id: str | None = None,
) -> AutonomousWorkflowResult:
    """Execute the end-to-end autonomous task workflow with durable boundaries."""
    task_id = input_data.task_id
    wf_id = workflow_id or f"wf-{task_id}-{uuid.uuid4().hex[:8]}"
    start_iso = datetime.now(UTC).isoformat()

    result = AutonomousWorkflowResult(
        workflow_id=wf_id,
        task_id=task_id,
        status=AutonomousWorkflowStatus.RUNNING,
        started_at=start_iso,
        updated_at=start_iso,
        durability_mode=_detect_durability_mode(),
    )

    _store_workflow_result(result)
    _persist_workflow_state_to_redis(result)

    def update_step(name: str, status: str, output: dict[str, Any] | None = None, error: str | None = None) -> None:
        rec = result.step_records.get(name) or WorkflowStepRecord(step_name=name, status=status)
        rec.status = status
        if output:
            rec.output = output
        if error:
            rec.error = error
        if status in ("COMPLETED", "FAILED"):
            rec.completed_at = datetime.now(UTC).isoformat()
        result.step_records[name] = rec
        if status == "COMPLETED" and name not in result.completed_steps:
            result.completed_steps.append(name)
        result.updated_at = datetime.now(UTC).isoformat()
        _persist_workflow_state_to_redis(result)
        try:
            from app.services.sse_redis_streams import emit_sse_event_nonblocking, publish_task_step_event

            emit_sse_event_nonblocking(
                publish_task_step_event(
                    user_id=input_data.actor_id or "system",
                    task_id=task_id,
                    workflow_id=wf_id,
                    step_name=name,
                    step_status=status,
                    output=output or {},
                    error=error,
                )
            )
        except Exception as exc:
            logger.debug("publish_task_step_sse_failed: %s", exc)

    def _complete_step(name: str, output: dict[str, Any] | None = None) -> None:
        update_step(name, "COMPLETED", output)
        result.current_step = None

    def _check_not_cancelled() -> None:
        if is_workflow_cancelled(task_id):
            raise _WorkflowCancelledError(f"Task '{task_id}' was cancelled.")

    try:
        # Step 1: Validate Approval
        _check_not_cancelled()
        result.status = AutonomousWorkflowStatus.RUNNING
        result.current_step = "VALIDATE_APPROVAL"
        publish_workflow_event(task_id, wf_id, "WORKFLOW_STARTED", "Autonomous workflow initiated.", user_id=input_data.actor_id)
        update_step("VALIDATE_APPROVAL", "RUNNING")
        appr_out = step_validate_approval(task_id, input_data.actor_id, input_data.approved_plan_version)
        _complete_step("VALIDATE_APPROVAL", appr_out)

        # Step 2: Initialize Workspace
        _check_not_cancelled()
        result.current_step = "INITIALIZE_WORKSPACE"
        update_step("INITIALIZE_WORKSPACE", "RUNNING")
        ws_out = step_initialize_workspace(task_id)
        _complete_step("INITIALIZE_WORKSPACE", ws_out)

        # Step 3: Execute Approved Plan & Synthesize Missing Edits
        _check_not_cancelled()
        result.status = AutonomousWorkflowStatus.SYNTHESIZING
        result.current_step = "EXECUTE_APPROVED_PLAN"
        publish_workflow_event(task_id, wf_id, "SYNTHESIS_STARTED", "Executing plan steps and synthesizing missing edits.", user_id=input_data.actor_id)
        update_step("EXECUTE_APPROVED_PLAN", "RUNNING")
        plan_out = step_execute_plan_and_synthesize(task_id, input_data.step_payloads, input_data.actor_id)
        _complete_step("EXECUTE_APPROVED_PLAN", plan_out)

        # Step 4: Validate Plan-Bound Diff
        _check_not_cancelled()
        result.status = AutonomousWorkflowStatus.VALIDATING
        result.current_step = "VALIDATE_PLAN_BOUND_DIFF"
        update_step("VALIDATE_PLAN_BOUND_DIFF", "RUNNING")
        diff_out = step_validate_plan_bound_diff(task_id)
        _complete_step("VALIDATE_PLAN_BOUND_DIFF", diff_out)

        # Step 5: Run Tests and Bounded Self-Repair
        if input_data.run_tests:
            _check_not_cancelled()
            result.status = AutonomousWorkflowStatus.TESTING
            result.current_step = "RUN_TESTS_AND_REPAIR"
            publish_workflow_event(task_id, wf_id, "TESTS_STARTED", "Running workspace test suites.", user_id=input_data.actor_id)
            update_step("RUN_TESTS_AND_REPAIR", "RUNNING")
            test_out = step_run_tests_and_repair(task_id, input_data.auto_repair, input_data.actor_id)
            _complete_step("RUN_TESTS_AND_REPAIR", test_out)

        # Step 6: Independent Verification
        _check_not_cancelled()
        result.status = AutonomousWorkflowStatus.VERIFYING
        result.current_step = "RUN_INDEPENDENT_VERIFICATION"
        publish_workflow_event(task_id, wf_id, "VERIFICATION_STARTED", "Conducting independent verification.", user_id=input_data.actor_id)
        update_step("RUN_INDEPENDENT_VERIFICATION", "RUNNING")
        ver_out = step_run_independent_verification(task_id, input_data.actor_id)
        _complete_step("RUN_INDEPENDENT_VERIFICATION", ver_out)
        result.verification = ver_out

        # Step 7: Draft PR Publication
        if input_data.publication_authorized:
            _check_not_cancelled()
            result.current_step = "PUBLISH_DRAFT_PR"
            update_step("PUBLISH_DRAFT_PR", "RUNNING")
            pr_out = step_publish_draft_pr_if_authorized(
                task_id=task_id,
                publication_authorized=True,
                pr_title=input_data.pr_title,
                pr_body=input_data.pr_body,
                actor_id=input_data.actor_id,
            )
            _complete_step("PUBLISH_DRAFT_PR", pr_out or {})
            result.pull_request = pr_out

        # Complete Workflow
        result.status = AutonomousWorkflowStatus.COMPLETED
        result.current_step = None
        result.completed_at = datetime.now(UTC).isoformat()
        result.updated_at = result.completed_at
        _store_workflow_result(result)
        _persist_workflow_state_to_redis(result)
        publish_workflow_event(task_id, wf_id, "WORKFLOW_COMPLETED", "Autonomous workflow completed successfully.", user_id=input_data.actor_id)

    except _WorkflowCancelledError as cancel_exc:
        cancel_msg = redact(str(cancel_exc))
        logger.info("autonomous_workflow_cancelled", extra={"task_id": task_id, "workflow_id": wf_id})
        in_flight_step = result.current_step
        result.status = AutonomousWorkflowStatus.CANCELLED
        result.current_step = None
        result.error_summary = cancel_msg
        result.completed_at = datetime.now(UTC).isoformat()
        result.updated_at = result.completed_at
        if in_flight_step:
            update_step(in_flight_step, "FAILED", error=cancel_msg)
        _store_workflow_result(result)
        _persist_workflow_state_to_redis(result)
        publish_workflow_event(
            task_id,
            wf_id,
            "WORKFLOW_CANCELLED",
            cancel_msg,
            payload={"status": AutonomousWorkflowStatus.CANCELLED.value},
            user_id=input_data.actor_id,
        )

    except Exception as exc:
        err_msg = redact(str(exc))
        logger.error("autonomous_workflow_step_failed", extra={"task_id": task_id, "workflow_id": wf_id, "error": err_msg})
        result.status = AutonomousWorkflowStatus.FAILED
        result.error_summary = err_msg
        result.completed_at = datetime.now(UTC).isoformat()
        result.updated_at = result.completed_at
        if result.current_step:
            update_step(result.current_step, "FAILED", error=err_msg)
        _store_workflow_result(result)
        _persist_workflow_state_to_redis(result)
        publish_workflow_event(task_id, wf_id, "WORKFLOW_FAILED", f"Autonomous workflow failed: {err_msg}", payload={"error": err_msg}, user_id=input_data.actor_id)

    return result


# ---------------------------------------------------------------------------
# Workflow Registry & Asynchronous Submission
# ---------------------------------------------------------------------------

def _load_workflow_from_db(task_id: str) -> AutonomousWorkflowResult | None:
    """Fallback lookup reconstructing active workflow status from AgentTask when evicted from memory."""
    try:
        from app.models.task import AgentTask, TaskStatus

        with SessionLocal() as db:
            task = db.get(AgentTask, UUID(str(task_id)))
            if not task:
                return None
            status_map = {
                TaskStatus.WORKSPACE_SETUP.value: AutonomousWorkflowStatus.RUNNING,
                TaskStatus.EXECUTING.value: AutonomousWorkflowStatus.RUNNING,
                TaskStatus.TESTING.value: AutonomousWorkflowStatus.TESTING,
                TaskStatus.REPAIRING.value: AutonomousWorkflowStatus.REPAIRING,
                TaskStatus.VERIFYING.value: AutonomousWorkflowStatus.VERIFYING,
                TaskStatus.PUBLISHING.value: AutonomousWorkflowStatus.RUNNING,
                TaskStatus.READY_FOR_PUBLICATION.value: AutonomousWorkflowStatus.COMPLETED,
                TaskStatus.DRAFT_PR_CREATED.value: AutonomousWorkflowStatus.COMPLETED,
                TaskStatus.FAILED.value: AutonomousWorkflowStatus.FAILED,
                TaskStatus.CANCELLED.value: AutonomousWorkflowStatus.CANCELLED,
            }
            raw_status = getattr(task.status, "value", task.status)
            wf_status = status_map.get(str(raw_status))
            if wf_status is None:
                return None
            return AutonomousWorkflowResult(
                workflow_id=f"db-{task.id}",
                task_id=str(task.id),
                status=wf_status,
                started_at=task.created_at.isoformat() if task.created_at else datetime.now(UTC).isoformat(),
                updated_at=task.updated_at.isoformat() if task.updated_at else datetime.now(UTC).isoformat(),
                durability_mode=_detect_durability_mode(),
            )
    except Exception as exc:
        logger.debug("workflow_db_fallback_load_skipped: %s", exc)
        return None


def _select_fresher_workflow_state(
    local_wf: AutonomousWorkflowResult | None,
    redis_wf: AutonomousWorkflowResult | None,
) -> AutonomousWorkflowResult | None:
    if redis_wf is None:
        return local_wf
    if local_wf is None:
        return redis_wf
    if redis_wf.workflow_id != local_wf.workflow_id:
        return redis_wf if redis_wf.updated_at > local_wf.updated_at else local_wf
    if local_wf.status == AutonomousWorkflowStatus.QUEUED and redis_wf.status != AutonomousWorkflowStatus.QUEUED:
        return redis_wf
    if redis_wf.updated_at > local_wf.updated_at:
        return redis_wf
    if len(redis_wf.completed_steps) > len(local_wf.completed_steps):
        return redis_wf
    return local_wf


def get_workflow_state(task_id: str) -> AutonomousWorkflowResult | None:
    """Retrieve latest recorded workflow state across memory and Redis."""
    with _registry_lock:
        wf_id = _task_to_workflow.get(task_id)
        local_wf = _active_workflows.get(wf_id) if wf_id else None

    redis_wf = _load_workflow_state_from_redis(f"{_WORKFLOW_STATE_KEY_PREFIX}{task_id}")
    candidate = _select_fresher_workflow_state(local_wf, redis_wf)
    if candidate is not None and candidate is redis_wf:
        _store_workflow_result(candidate)
    if candidate is not None and candidate.status in (
        AutonomousWorkflowStatus.QUEUED,
        AutonomousWorkflowStatus.CLAIMED,
    ):
        db_wf = _load_workflow_from_db(task_id)
        if db_wf is not None and db_wf.status in _TERMINAL_WORKFLOW_STATUSES:
            candidate.status = db_wf.status
            candidate.updated_at = db_wf.updated_at
            _store_workflow_result(candidate)
    return candidate


def get_active_workflow(task_id: str) -> AutonomousWorkflowResult | None:
    """Retrieve currently active workflow for task_id, synchronizing across memory, Redis, and DB."""
    wf = get_workflow_state(task_id)
    if wf is not None:
        return wf if wf.status not in _TERMINAL_WORKFLOW_STATUSES else None
    db_wf = _load_workflow_from_db(task_id)
    if db_wf and db_wf.status not in _TERMINAL_WORKFLOW_STATUSES:
        return db_wf
    return None


def get_workflow_by_id(workflow_id: str) -> AutonomousWorkflowResult | None:
    """Retrieve workflow record by workflow_id."""
    with _registry_lock:
        local_wf = _active_workflows.get(workflow_id)
    redis_wf = _load_workflow_state_from_redis(f"{_WORKFLOW_BY_ID_KEY_PREFIX}{workflow_id}")
    candidate = _select_fresher_workflow_state(local_wf, redis_wf)
    if candidate is not None:
        if candidate is redis_wf:
            _store_workflow_result(candidate)
        return candidate
    if workflow_id.startswith("db-"):
        return _load_workflow_from_db(workflow_id[3:])
    return None


def submit_autonomous_workflow(
    input_data: AutonomousWorkflowInput,
    background: bool = True,
) -> tuple[AutonomousWorkflowResult, bool]:
    """Submit autonomous workflow idempotently.

    In production (`APP_ENV=production`), background execution MUST dispatch to the
    durable Redis workflow queue and NEVER falls back to an in-process API daemon thread.

    Returns:
        (result, is_new_submission)
    """
    from app.core.config import get_settings
    from app.core.errors import APIError, ErrorCode

    settings = get_settings()
    task_id = input_data.task_id
    idempotency_key = f"{task_id}:v{input_data.approved_plan_version or 0}"

    with _registry_lock:
        existing = get_active_workflow(task_id)
        if existing:
            return existing, False

        wf_id = f"wf-{task_id}-{uuid.uuid4().hex[:8]}"
        start_iso = datetime.now(UTC).isoformat()
        result = AutonomousWorkflowResult(
            workflow_id=wf_id,
            task_id=task_id,
            status=AutonomousWorkflowStatus.QUEUED,
            started_at=start_iso,
            updated_at=start_iso,
            durability_mode=_detect_durability_mode(),
        )
        _store_workflow_result(result)

    if background:
        is_prod = getattr(settings, "is_production", False)
        allow_thread_fallback = (
            not is_prod or bool(getattr(settings, "allow_api_thread_workflow_fallback", False))
        )

        if is_prod and not allow_thread_fallback:
            from app.workers.workflow_worker import enqueue_workflow_job, is_workflow_worker_alive

            try:
                redis_client = get_redis()
                if redis_client is None:
                    raise RuntimeError("Redis client is unavailable.")
                result.durability_mode = "REDIS_WORKER"
                worker_alive = is_workflow_worker_alive(redis_client)
                if not worker_alive:
                    logger.warning(
                        "workflow_queued_without_live_worker_heartbeat",
                        extra={"task_id": task_id, "workflow_id": wf_id},
                    )
                _store_workflow_result(result)
                _persist_workflow_state_to_redis(result)
                payload = {
                    "workflow_id": wf_id,
                    "idempotency_key": idempotency_key,
                    **input_data.model_dump(mode="json"),
                }
                enqueue_workflow_job(redis_client, payload)
                return result, True
            except Exception as exc:
                logger.error(
                    "production_workflow_enqueue_failed",
                    extra={"task_id": task_id, "workflow_id": wf_id, "error": redact(str(exc))},
                )
                with _registry_lock:
                    _active_workflows.pop(wf_id, None)
                    if _task_to_workflow.get(task_id) == wf_id:
                        _task_to_workflow.pop(task_id, None)
                raise APIError(
                    503,
                    ErrorCode.SERVICE_UNAVAILABLE,
                    "Workflow worker queue is currently unavailable; autonomous execution cannot run inside the API process.",
                    retryable=True,
                ) from exc

        try:
            from app.workers.workflow_worker import enqueue_workflow_job, is_workflow_worker_alive

            redis_client = get_redis()
            if is_workflow_worker_alive(redis_client):
                result.durability_mode = "REDIS_WORKER"
                _store_workflow_result(result)
                _persist_workflow_state_to_redis(result)
                payload = {
                    "workflow_id": wf_id,
                    "idempotency_key": idempotency_key,
                    **input_data.model_dump(mode="json"),
                }
                enqueue_workflow_job(redis_client, payload)
                return result, True
        except Exception as exc:
            logger.debug("workflow_worker_dispatch_fallback_to_thread: %s", exc)

        # Development-only fallback: launch workflow in a bounded daemon thread
        t = threading.Thread(
            target=run_autonomous_task_workflow,
            args=(input_data, wf_id),
            daemon=True,
            name=f"WorkflowThread-{wf_id}",
        )
        t.start()
    else:
        run_autonomous_task_workflow(input_data, wf_id)

    return result, True
