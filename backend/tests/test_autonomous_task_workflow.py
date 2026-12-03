"""Comprehensive Test Suite for Durable Autonomous Task Workflow Execution (Issue #202 / Issue #203).

Covers:
1. Workflow submission, stable workflow_id, and HTTP 202 Accepted.
2. Duplicate submission prevention and idempotency.
3. Step execution sequence with DBOS durable steps.
4. Approval gate validation (ADR-010).
5. Plan version mismatch invalidation.
6. Plan-bound diff validation and unauthorized file rejection.
7. Step checkpointing at each phase.
8. Status tracking and GET /workflow-status response schema.
9. Progress event publishing to platform_events.
"""

from __future__ import annotations

import json
import uuid
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from ai.workflows.workflow_models import (
    AutonomousWorkflowInput,
    AutonomousWorkflowResult,
    AutonomousWorkflowStatus,
)
from ai.workflows.autonomous_task_workflow import (
    get_active_workflow,
    publish_workflow_event,
    run_autonomous_task_workflow,
    submit_autonomous_workflow,
)
from app.main import app
from app.models.task import AgentTask, TaskStatus
from app.models.user import User


# ---------------------------------------------------------------------------
# Unit Tests for Workflow Engine
# ---------------------------------------------------------------------------

def test_workflow_submission_idempotency():
    task_id = str(uuid.uuid4())
    input_data = AutonomousWorkflowInput(
        task_id=task_id,
        approved_plan_version=1,
        run_tests=False,
        auto_repair=False,
    )

    with patch("ai.workflows.autonomous_task_workflow.run_autonomous_task_workflow") as mock_run:
        # First submission -> new workflow
        wf1, is_new1 = submit_autonomous_workflow(input_data, background=False)
        assert wf1 is not None
        assert wf1.task_id == task_id
        assert is_new1 is True
        mock_run.assert_called_once()

        # Second submission for same task while active or recorded -> returns existing
        wf2, is_new2 = submit_autonomous_workflow(input_data, background=False)
        assert wf2.task_id == task_id
        assert is_new2 is False
        assert wf2.workflow_id == wf1.workflow_id


def test_publish_workflow_event():
    with patch("ai.workflows.autonomous_task_workflow.get_redis") as mock_get_redis:
        mock_redis = MagicMock()
        mock_get_redis.return_value = mock_redis

        publish_workflow_event(
            task_id="t-1",
            workflow_id="wf-1",
            event_type="WORKFLOW_STARTED",
            message="Workflow started",
            payload={"step": 1},
        )

        mock_redis.publish.assert_called_once()
        args = mock_redis.publish.call_args[0]
        assert args[0] == "platform_events"
        payload = json.loads(args[1])
        assert payload["type"] == "WORKFLOW_STARTED"
        assert payload["data"]["task_id"] == "t-1"
        assert payload["data"]["workflow_id"] == "wf-1"


@patch("ai.workflows.autonomous_task_workflow.step_validate_approval")
@patch("ai.workflows.autonomous_task_workflow.step_initialize_workspace")
@patch("ai.workflows.autonomous_task_workflow.step_execute_plan_and_synthesize")
@patch("ai.workflows.autonomous_task_workflow.step_validate_plan_bound_diff")
@patch("ai.workflows.autonomous_task_workflow.step_run_tests_and_repair")
@patch("ai.workflows.autonomous_task_workflow.step_run_independent_verification")
@patch("ai.workflows.autonomous_task_workflow.step_publish_draft_pr_if_authorized")
def test_full_durable_workflow_success_sequence(
    mock_pub,
    mock_ver,
    mock_test,
    mock_diff,
    mock_plan,
    mock_ws,
    mock_appr,
):
    mock_appr.return_value = {"task_id": "t-1", "plan_version": 1}
    mock_ws.return_value = {"workspace_path": "/tmp/ws"}
    mock_plan.return_value = {"task_id": "t-1", "step_count": 2}
    mock_diff.return_value = {"is_valid": True, "modified_files": ["app.py"]}
    mock_test.return_value = {"test_status": "PASSED"}
    mock_ver.return_value = {"status": "PASSED", "verified_revision": "abc1234"}
    mock_pub.return_value = {"pr_number": 10, "pr_url": "https://github.com/pr/10"}

    input_data = AutonomousWorkflowInput(
        task_id=str(uuid.uuid4()),
        approved_plan_version=1,
        run_tests=True,
        auto_repair=True,
        publication_authorized=True,
    )

    res = run_autonomous_task_workflow(input_data)

    assert res.status == AutonomousWorkflowStatus.COMPLETED
    assert "VALIDATE_APPROVAL" in res.completed_steps
    assert "INITIALIZE_WORKSPACE" in res.completed_steps
    assert "EXECUTE_APPROVED_PLAN" in res.completed_steps
    assert "VALIDATE_PLAN_BOUND_DIFF" in res.completed_steps
    assert "RUN_TESTS_AND_REPAIR" in res.completed_steps
    assert "RUN_INDEPENDENT_VERIFICATION" in res.completed_steps
    assert "PUBLISH_DRAFT_PR" in res.completed_steps
    assert res.pull_request == {"pr_number": 10, "pr_url": "https://github.com/pr/10"}
    assert res.error_summary is None


@patch("ai.workflows.autonomous_task_workflow.step_validate_approval")
def test_workflow_fails_safely_when_approval_missing(mock_appr):
    mock_appr.side_effect = ValueError("Task has no approved plan. Approval gate violation (ADR-010).")

    input_data = AutonomousWorkflowInput(
        task_id=str(uuid.uuid4()),
        approved_plan_version=1,
    )

    res = run_autonomous_task_workflow(input_data)

    assert res.status == AutonomousWorkflowStatus.FAILED
    assert "Approval gate violation" in (res.error_summary or "")
    assert res.step_records["VALIDATE_APPROVAL"].status == "FAILED"


def test_workflow_short_circuits_and_respects_flags_when_diff_invalid():
    call_order: list[str] = []

    def mk(name: str, val):
        def _fn(*a, **kw):
            call_order.append(name)
            return val

        return _fn

    with (
        patch("ai.workflows.autonomous_task_workflow.step_validate_approval", side_effect=mk("approval", {"plan_version": 2})),
        patch("ai.workflows.autonomous_task_workflow.step_initialize_workspace", side_effect=mk("ws", {"workspace_path": "/tmp/w"})),
        patch("ai.workflows.autonomous_task_workflow.step_execute_plan_and_synthesize", side_effect=mk("exec", {"step_count": 1})),
        patch("ai.workflows.autonomous_task_workflow.step_validate_plan_bound_diff", side_effect=ValueError("Unauthorized file outside plan scope")),
        patch("ai.workflows.autonomous_task_workflow.step_run_tests_and_repair", side_effect=mk("tests", {"test_status": "PASSED"})),
        patch("ai.workflows.autonomous_task_workflow.step_run_independent_verification", side_effect=mk("verify", {"status": "PASSED"})),
        patch("ai.workflows.autonomous_task_workflow.step_publish_draft_pr_if_authorized", side_effect=mk("publish", {"pr_number": 1})),
    ):
        res = run_autonomous_task_workflow(
            AutonomousWorkflowInput(
                task_id=str(uuid.uuid4()),
                approved_plan_version=2,
                run_tests=True,
                auto_repair=True,
                publication_authorized=True,
            )
        )

    assert res.status == AutonomousWorkflowStatus.FAILED
    assert call_order == ["approval", "ws", "exec"]
    assert "tests" not in call_order
    assert "verify" not in call_order
    assert "publish" not in call_order
    assert res.completed_steps == ["VALIDATE_APPROVAL", "INITIALIZE_WORKSPACE", "EXECUTE_APPROVED_PLAN"]
    assert "Unauthorized file outside plan scope" in (res.error_summary or "")


def test_workflow_skips_tests_and_publication_when_flags_false():
    call_order: list[str] = []

    with (
        patch("ai.workflows.autonomous_task_workflow.step_validate_approval", side_effect=lambda *a, **kw: call_order.append("approval") or {}),
        patch("ai.workflows.autonomous_task_workflow.step_initialize_workspace", side_effect=lambda *a, **kw: call_order.append("ws") or {}),
        patch("ai.workflows.autonomous_task_workflow.step_execute_plan_and_synthesize", side_effect=lambda *a, **kw: call_order.append("exec") or {}),
        patch("ai.workflows.autonomous_task_workflow.step_validate_plan_bound_diff", side_effect=lambda *a, **kw: call_order.append("diff") or {}),
        patch("ai.workflows.autonomous_task_workflow.step_run_tests_and_repair", side_effect=lambda *a, **kw: call_order.append("tests") or {}),
        patch("ai.workflows.autonomous_task_workflow.step_run_independent_verification", side_effect=lambda *a, **kw: call_order.append("verify") or {"status": "PASSED"}),
        patch("ai.workflows.autonomous_task_workflow.step_publish_draft_pr_if_authorized", side_effect=lambda *a, **kw: call_order.append("publish") or {}),
    ):
        res = run_autonomous_task_workflow(
            AutonomousWorkflowInput(
                task_id=str(uuid.uuid4()),
                approved_plan_version=1,
                run_tests=False,
                auto_repair=False,
                publication_authorized=False,
            )
        )

    assert res.status == AutonomousWorkflowStatus.COMPLETED
    assert call_order == ["approval", "ws", "exec", "diff", "verify"]
    assert res.pull_request is None


# ---------------------------------------------------------------------------
# API Integration Tests (HTTP 202 & Workflow Status)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("revision", "backend", "expected_status"),
    [("a" * 40, "local", 202), ("main", "local", 409), ("a" * 40, "runner", 503)],
)
def test_api_run_workflow_checks_preflight(client, db_session, test_user, auth_headers, monkeypatch, revision, backend, expected_status):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "sandbox_backend", backend)
    monkeypatch.setattr(get_settings(), "task_workspace_root", None)
    task_id = uuid.uuid4()
    task = AgentTask(
        id=task_id,
        repository_id=uuid.uuid4(),
        user_id=test_user.id,
        title="Test Task",
        description="Autonomous workflow test",
        status=TaskStatus.APPROVED.value,
        base_revision=revision,
    )
    db_session.add(task)
    db_session.commit()

    # Mock task ownership, approved plan, and prevent background DBOS execution from trying live DB
    monkeypatch.setattr("app.api.v1.tasks._owned_task", lambda tid, req, db, min_role=None: (task, test_user.id))
    monkeypatch.setattr("app.repositories.task_repository.TaskRepository.verify_execution_approval_gate", lambda self, candidate: MagicMock(plan_version=1, base_revision=revision))
    monkeypatch.setattr("ai.workflows.autonomous_task_workflow.run_autonomous_task_workflow", lambda *a, **kw: None)

    # Call run-workflow with async_execution=True
    resp = client.post(
        f"/api/v1/tasks/{task_id}/run-workflow",
        headers=auth_headers,
        json={"async_execution": True, "run_tests": False},
    )

    assert resp.status_code == expected_status, resp.text
    if expected_status != 202:
        message = resp.json()["error"]["message"]
        assert ("indexed commit SHA" if expected_status == 409 else "TASK_WORKSPACE_ROOT") in message
        return
    data = resp.json()
    assert data["task_id"] == str(task_id)
    assert data["status"] in ("QUEUED", "RUNNING")
    assert "workflow_id" in data
    assert f"/api/v1/tasks/{task_id}/workflow-status" in data["status_url"]


def test_api_workflow_status_endpoint(client, db_session, test_user, auth_headers, monkeypatch):
    task_id = uuid.uuid4()
    task = AgentTask(
        id=task_id,
        repository_id=uuid.uuid4(),
        user_id=test_user.id,
        title="Test Task 2",
        description="Autonomous workflow status test",
        status=TaskStatus.DRAFT_PR_CREATED.value,
        base_revision="main",
    )
    db_session.add(task)
    db_session.commit()

    monkeypatch.setattr("app.api.v1.tasks._owned_task", lambda tid, req, db, min_role=None: (task, test_user.id))

    resp = client.get(
        f"/api/v1/tasks/{task_id}/workflow-status",
        headers=auth_headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["task_id"] == str(task_id)
    assert data["status"] == "COMPLETED"
    assert data["progress_percentage"] == 100
    assert "durability_mode" in data
    assert data["durability_mode"] in ("NATIVE_TRANSIENT", "DBOS_DURABLE", "REDIS_WORKER")


def test_redis_worker_cross_process_workflow_status_sync(monkeypatch, fake_redis) -> None:
    """Web process must see worker process state updates stored in Redis instead of stale QUEUED."""
    from ai.workflows import autonomous_task_workflow as wf_mod

    task_id = str(uuid.uuid4())
    input_data = AutonomousWorkflowInput(task_id=task_id, approved_plan_version=1, run_tests=False)

    monkeypatch.setattr(wf_mod, "get_redis", lambda: fake_redis)
    monkeypatch.setattr("app.workers.workflow_worker.is_workflow_worker_alive", lambda _r: True)
    monkeypatch.setattr("app.workers.workflow_worker.enqueue_workflow_job", lambda _r, _p: 1)

    res, is_new = wf_mod.submit_autonomous_workflow(input_data, background=True)
    assert is_new is True
    assert res.durability_mode == "REDIS_WORKER"
    assert res.status == AutonomousWorkflowStatus.QUEUED

    # Simulate a separate workflow_worker process finishing the job and persisting state to Redis
    worker_done = AutonomousWorkflowResult(
        workflow_id=res.workflow_id,
        task_id=task_id,
        status=AutonomousWorkflowStatus.COMPLETED,
        completed_steps=["VALIDATE_APPROVAL", "EXECUTE_APPROVED_PLAN"],
        durability_mode="REDIS_WORKER",
        updated_at="2099-01-01T00:00:00+00:00",
    )
    wf_mod._persist_workflow_state_to_redis(worker_done)

    # Web process queries state and gets COMPLETED (not stuck on local QUEUED)
    fetched = wf_mod.get_workflow_state(task_id)
    assert fetched is not None
    assert fetched.status == AutonomousWorkflowStatus.COMPLETED
    assert fetched.completed_steps == ["VALIDATE_APPROVAL", "EXECUTE_APPROVED_PLAN"]
    assert wf_mod.get_active_workflow(task_id) is None

    # RunnerClient propagates execute timeout_seconds > 60s to HTTP request timeout
    from sandbox.runner_client import RunnerClient

    captured_timeouts: list[float] = []
    client_inst = RunnerClient(base_url="http://localhost:8080", auth_secret="secret", timeout=60.0)
    try:
        mock_resp = MagicMock()
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = {
            "success": True,
            "command": "pytest",
            "exit_code": 0,
            "stdout": "1 passed",
            "stderr": "",
            "duration_ms": 100.0,
        }

        def fake_post(url, json=None, timeout=None):
            captured_timeouts.append(timeout)
            return mock_resp

        monkeypatch.setattr(client_inst._client, "post", fake_post)
        client_inst.execute("task-1", "pytest", timeout_seconds=120)
        assert captured_timeouts and captured_timeouts[0] >= 130.0
    finally:
        client_inst.close()


@patch("ai.workflows.autonomous_task_workflow.step_validate_approval")
@patch("ai.workflows.autonomous_task_workflow.step_initialize_workspace")
@patch("ai.workflows.autonomous_task_workflow.step_execute_plan_and_synthesize")
def test_workflow_halts_cleanly_when_cancelled_mid_execution(
    mock_plan,
    mock_ws,
    mock_appr,
    monkeypatch,
    fake_redis,
) -> None:
    """Mid-workflow cancellation halts before subsequent steps and marks status CANCELLED."""
    from ai.workflows import autonomous_task_workflow as wf_mod

    task_id = str(uuid.uuid4())
    monkeypatch.setattr(wf_mod, "get_redis", lambda: fake_redis)

    mock_appr.return_value = {"task_id": task_id, "plan_version": 1}

    def cancel_during_ws(_tid: str):
        wf_mod.request_workflow_cancellation(task_id)
        return {"workspace_path": "/tmp/ws"}

    mock_ws.side_effect = cancel_during_ws

    res = run_autonomous_task_workflow(
        AutonomousWorkflowInput(
            task_id=task_id,
            approved_plan_version=1,
            run_tests=True,
            auto_repair=True,
        )
    )

    assert res.status == AutonomousWorkflowStatus.CANCELLED
    assert res.current_step is None
    assert "VALIDATE_APPROVAL" in res.completed_steps
    assert "INITIALIZE_WORKSPACE" in res.completed_steps
    assert res.step_records["VALIDATE_APPROVAL"].status == "COMPLETED"
    assert res.step_records["VALIDATE_APPROVAL"].error is None
    assert res.step_records["INITIALIZE_WORKSPACE"].status == "COMPLETED"
    assert res.step_records["INITIALIZE_WORKSPACE"].error is None
    assert "EXECUTE_APPROVED_PLAN" not in res.step_records
    mock_plan.assert_not_called()


def test_is_workflow_cancelled_checks_db_when_redis_unavailable(db_session, test_user, monkeypatch) -> None:
    """is_workflow_cancelled falls back to AgentTask.status == CANCELLED if Redis has no cancel flag."""
    from contextlib import nullcontext
    from ai.workflows import autonomous_task_workflow as wf_mod

    task = AgentTask(
        id=uuid.uuid4(),
        repository_id=uuid.uuid4(),
        user_id=test_user.id,
        title="Cancelled task",
        description="DB cancellation fallback check",
        status=TaskStatus.CANCELLED.value,
        base_revision="main",
    )
    db_session.add(task)
    db_session.commit()

    monkeypatch.setattr(wf_mod, "get_redis", lambda: None)
    monkeypatch.setattr(wf_mod, "SessionLocal", lambda: nullcontext(db_session))
    assert wf_mod.is_workflow_cancelled(str(task.id)) is True

    task.status = TaskStatus.EXECUTING.value
    db_session.commit()
    assert wf_mod.is_workflow_cancelled(str(task.id)) is False


def test_get_workflow_state_syncs_claimed_to_db_cancelled(db_session, test_user, monkeypatch) -> None:
    """get_workflow_state upgrades stale CLAIMED status when DB records CANCELLED."""
    from contextlib import nullcontext
    from ai.workflows import autonomous_task_workflow as wf_mod

    task = AgentTask(
        id=uuid.uuid4(),
        repository_id=uuid.uuid4(),
        user_id=test_user.id,
        title="Claimed then cancelled",
        description="DB sync check for CLAIMED status",
        status=TaskStatus.CANCELLED.value,
        base_revision="main",
    )
    db_session.add(task)
    db_session.commit()

    claimed = AutonomousWorkflowResult(
        workflow_id=f"wf-{task.id}-sync",
        task_id=str(task.id),
        status=AutonomousWorkflowStatus.CLAIMED,
    )
    wf_mod._store_workflow_result(claimed)
    monkeypatch.setattr(wf_mod, "get_redis", lambda: None)
    monkeypatch.setattr(wf_mod, "SessionLocal", lambda: nullcontext(db_session))

    fetched = wf_mod.get_workflow_state(str(task.id))
    assert fetched is not None
    assert fetched.status == AutonomousWorkflowStatus.CANCELLED

