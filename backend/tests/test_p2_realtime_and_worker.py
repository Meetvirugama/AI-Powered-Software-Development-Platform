"""TDD tests for Phase 2.1 & 2.2: Realtime task events, bounded workflow registry, worker, budgets, and checkpoints."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


def test_realtime_event_schemas_and_sse_publishers():
    """P2.1: TaskStatusUpdatedEvent and TaskStepUpdatedEvent publish typed SSE envelopes."""
    from app.schemas.realtime_events import TaskStatusUpdatedEvent, TaskStepUpdatedEvent
    from app.services.sse_redis_streams import (
        RedisStreamEventBroker,
        publish_task_status_event,
        publish_task_step_event,
    )

    ev_status = TaskStatusUpdatedEvent(
        task_id="task-1",
        status="EXECUTING",
        previous_status="APPROVED",
        workflow_id="wf-1",
        message="Execution started",
    )
    assert ev_status.task_id == "task-1"
    assert ev_status.status == "EXECUTING"

    ev_step = TaskStepUpdatedEvent(
        task_id="task-1",
        workflow_id="wf-1",
        step_name="EXECUTE_APPROVED_PLAN",
        step_status="RUNNING",
    )
    assert ev_step.step_name == "EXECUTE_APPROVED_PLAN"

    broker = RedisStreamEventBroker(redis_client=None)
    env1 = asyncio.run(
        publish_task_status_event(
            user_id="user-1",
            task_id="task-1",
            status="EXECUTING",
            workflow_id="wf-1",
            broker=broker,
        )
    )
    env2 = asyncio.run(
        publish_task_step_event(
            user_id="user-1",
            task_id="task-1",
            workflow_id="wf-1",
            step_name="VALIDATE_APPROVAL",
            step_status="COMPLETED",
            broker=broker,
        )
    )
    assert env1.event_type == "task.status.updated"
    assert env1.payload["task_id"] == "task-1"
    assert env1.payload["status"] == "EXECUTING"
    assert '"type":"task.status.updated"' in env1.to_sse_frame()
    assert env2.event_type == "task.step.updated"
    assert env2.payload["step_name"] == "VALIDATE_APPROVAL"
    assert env2.payload["step_status"] == "COMPLETED"


def test_workflow_worker_enqueue_heartbeat_and_process(monkeypatch):
    """P2.2: Redis workflow worker enqueues, detects heartbeat, and processes jobs."""
    from app.workers.workflow_worker import (
        WORKFLOW_HEARTBEAT_KEY,
        WORKFLOW_QUEUE_KEY,
        enqueue_workflow_job,
        is_workflow_worker_alive,
        process_workflow_job,
    )

    store: dict[str, str] = {}
    queues: dict[str, list[str]] = {}

    class FakeRedis:
        def get(self, k: str):
            return store.get(k)

        def set(self, k: str, v: str, ex: int | None = None):
            store[k] = v

        def rpush(self, k: str, v: str):
            queues.setdefault(k, []).append(v)
            return len(queues[k])

    fake_redis = FakeRedis()
    assert is_workflow_worker_alive(fake_redis) is False

    fake_redis.set(WORKFLOW_HEARTBEAT_KEY, '{"worker_id":"wf-1"}', ex=30)
    assert is_workflow_worker_alive(fake_redis) is True

    enqueue_workflow_job(fake_redis, {"workflow_id": "wf-99", "task_id": "t-99", "actor_id": "u-1"})
    assert len(queues[WORKFLOW_QUEUE_KEY]) == 1

    called: list[str] = []
    monkeypatch.setattr(
        "ai.workflows.autonomous_task_workflow.run_autonomous_task_workflow",
        lambda inp, workflow_id=None: called.append(f"{inp.task_id}:{workflow_id}"),
    )
    process_workflow_job('{"workflow_id": "wf-99", "task_id": "t-99", "actor_id": "u-1"}')
    assert called == ["t-99:wf-99"]


def test_autonomous_workflow_bounds_registry_and_dispatches_to_redis_worker(monkeypatch):
    """P2.2: workflow registry evicts terminal entries via OrderedDict cap and dispatches when worker alive."""
    from ai.workflows import autonomous_task_workflow as wf_mod

    with wf_mod._registry_lock:
        wf_mod._active_workflows.clear()
        wf_mod._task_to_workflow.clear()

    for i in range(6):
        wf_id = f"wf-done-{i}"
        t_id = f"task-done-{i}"
        wf_mod._store_workflow_result(
            wf_mod.AutonomousWorkflowResult(
                workflow_id=wf_id,
                task_id=t_id,
                status=wf_mod.AutonomousWorkflowStatus.COMPLETED,
                started_at="2026-01-01T00:00:00Z",
                updated_at="2026-01-01T00:00:00Z",
            ),
            max_entries=3,
        )
    assert len(wf_mod._active_workflows) <= 3

    enqueued: list[dict] = []
    monkeypatch.setattr("app.workers.workflow_worker.is_workflow_worker_alive", lambda _r: True)
    monkeypatch.setattr(
        "app.workers.workflow_worker.enqueue_workflow_job",
        lambda _r, payload: enqueued.append(payload),
    )
    monkeypatch.setattr("app.core.redis.get_redis", lambda: object())

    res, is_new = wf_mod.submit_autonomous_workflow(
        wf_mod.AutonomousWorkflowInput(task_id="task-redis-q", approved_plan_version=1),
        background=True,
    )
    assert is_new is True
    assert res.durability_mode == "REDIS_WORKER"
    assert len(enqueued) == 1 and enqueued[0]["task_id"] == "task-redis-q"


def test_orchestrator_enforces_budget_hard_cap(tmp_path):
    """P2.2: TaskExecutionOrchestrator enforces ExecutionBudgetManager hard cap before running steps."""
    from types import SimpleNamespace
    from ai.services.execution_budget_manager import BudgetExceededError, ExecutionBudget
    from app.services.task_execution_orchestrator import TaskExecutionOrchestrator
    from sandbox.workspace_manager import WorkspaceManager

    orch = TaskExecutionOrchestrator(workspace_manager=WorkspaceManager(base_workspaces_dir=tmp_path))
    orch.budget_manager.budget = ExecutionBudget(max_steps=1, used_steps=1)

    fake_task = SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001",
        repository_id="00000000-0000-0000-0000-000000000002",
        status="APPROVED",
        base_revision="a" * 40,
        plan_version=1,
        approved_plan_version=1,
        executions=[],
        repair_attempts_used=0,
        repair_attempts_max=3,
    )
    fake_plan = SimpleNamespace(
        plan_version=1,
        plan_hash="deadbeef1234567890",
        base_revision="a" * 40,
        steps=[SimpleNamespace(step_id="s1")],
    )
    fake_repo = MagicMock()
    fake_repo.verify_execution_approval_gate.return_value = fake_plan

    with pytest.raises(BudgetExceededError):
        orch.start_task_execution(task=fake_task, task_repo=fake_repo, run_steps=True)


def test_orchestrator_recovery_surfaces_checkpoint_steps(tmp_path):
    """P2.2: recover_interrupted_task preserves DB/in-memory checkpoint step details."""
    from types import SimpleNamespace
    from uuid import UUID
    from app.models.task import TaskStatus
    from app.services.task_execution_orchestrator import TaskExecutionOrchestrator
    from sandbox.workspace_manager import WorkspaceManager

    orch = TaskExecutionOrchestrator(workspace_manager=WorkspaceManager(base_workspaces_dir=tmp_path))
    tid = UUID("00000000-0000-0000-0000-000000000011")
    rid = UUID("00000000-0000-0000-0000-000000000012")
    orch.checkpoint_manager.save_checkpoint(
        task_id=str(tid),
        step_id="step-2",
        workspace_revision="a" * 40,
        completed_step_ids=["step-1", "step-2"],
    )

    fake_task = SimpleNamespace(
        id=tid,
        repository_id=rid,
        status=TaskStatus.FAILED.value,
        base_revision="a" * 40,
        plan_version=1,
        approved_plan_version=1,
        repair_attempts_used=1,
        repair_attempts_max=3,
        error_message="crash",
    )
    fake_repo = MagicMock()
    fake_repo.get_latest_checkpoint.return_value = None
    fake_repo.get_workspace_record.return_value = None

    def _transition(task_obj, new_status, **_kw):
        task_obj.status = new_status.value if hasattr(new_status, "value") else str(new_status)

    fake_repo.transition_status.side_effect = _transition
    res = orch.recover_interrupted_task(task=fake_task, task_repo=fake_repo)
    assert res["preserved_completed_steps"] == ["step-1", "step-2"]

