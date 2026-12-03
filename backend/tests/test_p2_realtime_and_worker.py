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


def test_durable_workflow_queue_claim_recovery_dlq_locks_and_no_prod_thread(monkeypatch):
    """Durable workflow queue supports atomic claim, crash recovery, DLQ, locks, and blocks prod API threads."""
    import json
    import time
    from ai.workflows.autonomous_task_workflow import (
        AutonomousWorkflowInput,
        AutonomousWorkflowStatus,
        submit_autonomous_workflow,
    )
    from app.core.errors import APIError
    from app.workers.workflow_worker import (
        WORKFLOW_DLQ_KEY,
        WORKFLOW_PROCESSING_KEY,
        WORKFLOW_QUEUE_KEY,
        WORKFLOW_RETRY_KEY,
        acquire_job_lease,
        acquire_task_lock,
        claim_workflow_job,
        enqueue_workflow_job,
        get_workflow_queue_metrics,
        promote_due_retry_jobs,
        recover_stale_workflow_jobs,
        release_job_lease,
        release_task_lock,
    )

    class _FakeDurableRedis:
        def __init__(self):
            self.kv, self.lists, self.zsets = {}, {}, {}

        def _alive(self, k):
            e = self.kv.get(k)
            if not e:
                return None
            v, exp = e
            if exp is not None and time.time() >= exp:
                self.kv.pop(k, None)
                return None
            return v

        def get(self, k):
            return self._alive(k)

        def set(self, k, v, *, nx=False, ex=None):
            if nx and self._alive(k) is not None:
                return False
            self.kv[k] = (str(v), time.time() + ex if ex else None)
            return True

        def delete(self, k):
            return 1 if self.kv.pop(k, None) is not None else 0

        def rpush(self, k, v):
            lst = self.lists.setdefault(k, [])
            lst.append(str(v))
            return len(lst)

        def lmove(self, s, d, ss, ds):
            lst = self.lists.get(s, [])
            if not lst:
                return None
            item = lst.pop(0) if ss == "LEFT" else lst.pop()
            self.lists.setdefault(d, []).append(item)
            return item

        def lrem(self, k, c, v):
            lst = self.lists.get(k, [])
            out, rem = [], 0
            for x in lst:
                if x == v and (c == 0 or rem < abs(c)):
                    rem += 1
                    continue
                out.append(x)
            self.lists[k] = out
            return rem

        def lrange(self, k, a, b):
            lst = self.lists.get(k, [])
            return list(lst[a:]) if b == -1 else list(lst[a : b + 1])

        def llen(self, k):
            return len(self.lists.get(k, []))

        def ltrim(self, k, a, b):
            lst = self.lists.get(k, [])
            self.lists[k] = lst[a:] if b == -1 else lst[a : b + 1]
            return True

        def zadd(self, k, m):
            self.zsets.setdefault(k, {}).update({str(a): float(b) for a, b in m.items()})
            return len(m)

        def zrangebyscore(self, k, mn, mx):
            return [a for a, b in self.zsets.get(k, {}).items() if mn <= b <= mx]

        def zrem(self, k, m):
            return 1 if self.zsets.get(k, {}).pop(str(m), None) is not None else 0

        def zcard(self, k):
            return len(self.zsets.get(k, {}))

    r = _FakeDurableRedis()
    assert enqueue_workflow_job(r, {"workflow_id": "wf-c1", "task_id": "t-c1", "max_retries": 1}, idempotency_key="t-c1:v1") == 1
    assert enqueue_workflow_job(r, {"workflow_id": "wf-c1", "task_id": "t-c1", "max_retries": 1}, idempotency_key="t-c1:v1") == 0
    assert claim_workflow_job(r) is not None and r.llen(WORKFLOW_PROCESSING_KEY) == 1
    assert recover_stale_workflow_jobs(r)["requeued"] == 1
    assert claim_workflow_job(r) is not None
    assert recover_stale_workflow_jobs(r)["dead_lettered"] == 1 and r.llen(WORKFLOW_DLQ_KEY) == 1

    assert acquire_task_lock(r, "t-c1", "wA", 60) is True
    assert acquire_task_lock(r, "t-c1", "wB", 60) is False
    release_task_lock(r, "t-c1", "wA")
    assert acquire_job_lease(r, "wf-c1", "wA", 60) is True
    assert acquire_job_lease(r, "wf-c1", "wB", 60) is False
    release_job_lease(r, "wf-c1", "wA")

    r.zadd(WORKFLOW_RETRY_KEY, {json.dumps({"workflow_id": "wf-r1", "task_id": "t-r1"}): time.time() - 1})
    assert promote_due_retry_jobs(r) == 1
    assert get_workflow_queue_metrics(r)["queue_depth"] == 1

    fake_settings = SimpleNamespace(
        is_production=True,
        allow_api_thread_workflow_fallback=False,
        workflow_worker_max_retries=3,
    )
    monkeypatch.setattr("app.core.config.get_settings", lambda: fake_settings)
    monkeypatch.setattr("ai.workflows.autonomous_task_workflow.get_redis", lambda: r)

    def _forbid_thread(*_a, **_kw):
        raise AssertionError("Production API must never spawn a workflow thread")

    monkeypatch.setattr("ai.workflows.autonomous_task_workflow.threading.Thread", _forbid_thread)
    res, is_new = submit_autonomous_workflow(
        AutonomousWorkflowInput(task_id="00000000-0000-0000-0000-000000000201", approved_plan_version=1),
        background=True,
    )
    assert is_new is True
    assert res.durability_mode == "REDIS_WORKER"
    assert res.status == AutonomousWorkflowStatus.QUEUED

    monkeypatch.setattr("ai.workflows.autonomous_task_workflow.get_redis", lambda: None)
    with pytest.raises(APIError) as exc_info:
        submit_autonomous_workflow(
            AutonomousWorkflowInput(task_id="00000000-0000-0000-0000-000000000202", approved_plan_version=1),
            background=True,
        )
    assert exc_info.value.status_code == 503


def test_runner_policy_two_phase_npm_ci_gvisor_and_workspace_security(monkeypatch, tmp_path):
    """Verify server-side runner policy, npm ci fail-closed Phase A, gVisor check, and workspace filtering."""
    from app.core.config import Settings
    from app.schemas.workspace import WorkspaceCommandResult
    from runner.main import resolve_server_network_policy
    from sandbox.container_backend import gvisor_runtime_registered
    from sandbox.exceptions import SandboxSecurityError
    from sandbox.two_phase_pipeline import TwoPhaseExecutionService
    from sandbox.workspace_security import copy_repository_safely

    assert resolve_server_network_policy(command="pytest", arguments=["-q"], execution_policy="offline_exec", requested_network_enabled=False) is False
    with pytest.raises(SandboxSecurityError):
        resolve_server_network_policy(command="pytest", arguments=["-q"], execution_policy="offline_exec", requested_network_enabled=True)
    with pytest.raises(SandboxSecurityError):
        resolve_server_network_policy(command="npm", arguments=["ci"], execution_policy="dependency_install", requested_network_enabled=True)
    assert resolve_server_network_policy(command="npm", arguments=["ci", "--ignore-scripts"], execution_policy="dependency_install", requested_network_enabled=True) is True

    pkg_dir = tmp_path / "node_proj"
    pkg_dir.mkdir()
    (pkg_dir / "package.json").write_text('{"name":"demo"}', encoding="utf-8")
    (pkg_dir / "package-lock.json").write_text('{"lockfileVersion":3}', encoding="utf-8")
    seen_calls = []

    class _FailInstallBackend:
        backend_type = "container"

        def execute(self, **kw):
            seen_calls.append(kw)
            return WorkspaceCommandResult(success=False, command=kw["command"], exit_code=1, stdout="", stderr="err", error="err")

    out = TwoPhaseExecutionService.run_two_phase_pipeline("t-npm", _FailInstallBackend(), pkg_dir, "npm", ["test"])
    assert len(seen_calls) == 1 and seen_calls[0]["arguments"][0] == "ci" and "--ignore-scripts" in seen_calls[0]["arguments"]
    assert out["phase_a_success"] is False and out["phase_b_test_result"] is None

    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/runsc" if name == "runsc" else None)
    monkeypatch.setattr(
        "sandbox.container_backend.subprocess.run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout='{"runc": {"path": "runc"}}'),
    )
    assert gvisor_runtime_registered() is False

    cfg = Settings(app_env="development")
    assert (cfg.sandbox_cpu_limit, cfg.sandbox_memory_limit, cfg.sandbox_pid_limit, cfg.sandbox_max_concurrent_tasks) == (1.0, "1536m", 128, 2)

    src, dst, outside = tmp_path / "src_repo", tmp_path / "dst_ws", tmp_path / "outside.txt"
    outside.write_text("host", encoding="utf-8")
    src.mkdir()
    (src / "app.py").write_text("print(1)\n", encoding="utf-8")
    (src / ".env.example").write_text("KEY=\n", encoding="utf-8")
    (src / ".npmrc").write_text("registry=https://example.invalid\n", encoding="utf-8")
    (src / "escape").symlink_to(outside)
    copy_repository_safely(src, dst, include_git=False)
    assert (dst / "app.py").is_file() and (dst / ".env.example").is_file()
    assert not (dst / ".npmrc").exists() and not (dst / "escape").exists()


