"""TDD tests for Phase 2.1 & 2.2: Realtime task events, bounded workflow registry, worker, budgets, and checkpoints."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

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


def test_loop_bound_gateway_handles_no_loop_streams_and_closes():
    """POLISH-01: _LoopBoundGateway works outside a loop and bridges generate_stream + aclose across loops."""
    import concurrent.futures
    from app.core.lifespan import _LoopBoundGateway

    class _FakeInnerGateway:
        def __init__(self):
            self.closed = False

        @property
        def provider_name(self):
            return "groq"

        async def generate(self, req):
            return f"gen:{req}"

        async def generate_with_tools(self, req):
            return f"tools:{req}"

        async def generate_stream(self, req):
            for part in ("a", "b", str(req)):
                yield part

        async def aclose(self):
            self.closed = True

    # Instantiation outside running loop should not raise RuntimeError
    gw_no_loop = _LoopBoundGateway(_FakeInnerGateway())
    assert gw_no_loop.loop is None

    async def _exercise_cross_loop():
        inner = _FakeInnerGateway()
        wrapped = _LoopBoundGateway(inner)
        assert wrapped.loop is asyncio.get_running_loop()

        def _worker_thread():
            async def _worker_calls():
                g = await wrapped.generate("hello")
                t = await wrapped.generate_with_tools("tool")
                chunks = [c async for c in wrapped.generate_stream("s")]
                await wrapped.aclose()
                return g, t, chunks

            return asyncio.run(_worker_calls())

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(_worker_thread)
            while not fut.done():
                await asyncio.sleep(0.01)
            return fut.result(), inner.closed

    (gen_res, tool_res, stream_chunks), closed = asyncio.run(_exercise_cross_loop())
    assert gen_res == "gen:hello"
    assert tool_res == "tools:tool"
    assert stream_chunks == ["a", "b", "s"]
    assert closed is True


def test_orchestrator_isolates_execution_budgets_across_tasks(tmp_path):
    """BUG-04: Single TaskExecutionOrchestrator isolates ExecutionBudgetManager per task_id."""
    from uuid import UUID
    from app.services.task_execution_orchestrator import TaskExecutionOrchestrator
    from sandbox.workspace_manager import WorkspaceManager

    orch = TaskExecutionOrchestrator(workspace_manager=WorkspaceManager(base_workspaces_dir=tmp_path))
    task_a_id = "00000000-0000-0000-0000-0000000000a1"
    task_b_id = "00000000-0000-0000-0000-0000000000b2"

    mgr_a = orch.get_budget_manager(task_a_id)
    for idx in range(50):
        mgr_a.record_step_attempt(f"step-{idx}")
    assert mgr_a.is_budget_exhausted()[0] is True

    mgr_b = orch.get_budget_manager(task_b_id)
    assert mgr_b is not mgr_a
    assert mgr_b.is_budget_exhausted()[0] is False
    assert orch.budget_manager.budget.used_steps == 0

    # Verify _record_step_executions_and_checkpoints updates task_b budget, not task_a or default template
    exec_result = SimpleNamespace(
        steps_executed=[
            SimpleNamespace(
                step_id="step-extra",
                action_type="edit",
                target_files=["a.py"],
                status="COMPLETED",
                duration_ms=500.0,
                output="ok",
                error_message=None,
            )
        ]
    )
    fake_task_b = SimpleNamespace(id=UUID(task_b_id), repository_id=UUID(task_a_id))
    fake_repo = MagicMock()
    orch._record_step_executions_and_checkpoints(
        task=fake_task_b,
        task_repo=fake_repo,
        meta=SimpleNamespace(base_revision="a" * 40),
        exec_result=exec_result,
        completed_step_ids=[],
    )
    assert mgr_b.budget.used_steps == 1
    assert orch.budget_manager.budget.used_steps == 0


@pytest.mark.asyncio
async def test_workflow_worker_multi_worker_heartbeat_reliable_dlq_and_recovery(monkeypatch):
    """BUG-13: workflow_worker uses per-worker heartbeats, BLMOVE processing/retry/DLQ, and stale recovery."""
    import json
    from app.workers import workflow_worker as ww

    store: dict[str, str] = {}
    lists: dict[str, list[str]] = {}

    class _ReliableFakeRedis:
        def get(self, k: str):
            return store.get(k)

        def set(self, k: str, v: str, nx: bool = False, ex: int | None = None):
            if nx and k in store:
                return False
            store[k] = v
            return True

        def delete(self, *keys: str):
            for k in keys:
                store.pop(k, None)

        def scan_iter(self, match: str | None = None, count: int | None = None):
            prefix = (match or "").rstrip("*")
            for k in list(store.keys()):
                if not match or k.startswith(prefix):
                    yield k

        def rpush(self, k: str, v: str):
            lists.setdefault(k, []).append(v)
            return len(lists[k])

        def lpush(self, k: str, v: str):
            lists.setdefault(k, []).insert(0, v)
            return len(lists[k])

        def lrange(self, k: str, start: int, end: int):
            arr = lists.get(k, [])
            return list(arr[start:] if end == -1 else arr[start : end + 1])

        def lrem(self, k: str, count: int, val: str):
            arr = lists.get(k, [])
            if val in arr:
                arr.remove(val)
                return 1
            return 0

        def ltrim(self, k: str, start: int, end: int):
            arr = lists.get(k, [])
            lists[k] = arr[start:] if end == -1 else arr[start : end + 1]
            return True

        def blmove(self, src: str, dst: str, timeout: int, src_side: str, dst_side: str):
            arr = lists.get(src, [])
            if not arr:
                return None
            item = arr.pop(0 if src_side == "LEFT" else -1)
            lists.setdefault(dst, [])
            if dst_side == "LEFT":
                lists[dst].insert(0, item)
            else:
                lists[dst].append(item)
            return item

    fake_redis = _ReliableFakeRedis()
    # Two workers alive; removing one must still keep is_workflow_worker_alive True
    fake_redis.set(f"{ww.WORKFLOW_WORKER_HEARTBEAT_PREFIX}w1", '{"worker_id":"w1"}', ex=30)
    fake_redis.set(f"{ww.WORKFLOW_WORKER_HEARTBEAT_PREFIX}w2", '{"worker_id":"w2"}', ex=30)
    assert ww.is_workflow_worker_alive(fake_redis) is True
    fake_redis.delete(f"{ww.WORKFLOW_WORKER_HEARTBEAT_PREFIX}w1")
    assert ww.is_workflow_worker_alive(fake_redis) is True
    fake_redis.delete(f"{ww.WORKFLOW_WORKER_HEARTBEAT_PREFIX}w2")
    assert ww.is_workflow_worker_alive(fake_redis) is False

    # Stale recovery when owning job lease is absent
    stale_payload = json.dumps(
        {
            "workflow_id": "wf-stale",
            "task_id": "task-stale",
            "attempt": 0,
            "max_retries": 3,
        }
    )
    fake_redis.rpush(ww.WORKFLOW_PROCESSING_KEY, stale_payload)
    recovered = ww.recover_stale_workflow_jobs(fake_redis)
    assert recovered["requeued"] == 1
    assert len(lists.get(ww.WORKFLOW_PROCESSING_KEY, [])) == 0
    assert len(lists.get(ww.WORKFLOW_QUEUE_KEY, [])) == 1

    # Exceeded retries move to dead-letter after loop execution
    lists[ww.WORKFLOW_QUEUE_KEY] = [
        json.dumps({"workflow_id": "wf-dlq", "task_id": "task-dlq", "attempt": 3, "max_retries": 3})
    ]
    monkeypatch.setattr(ww, "get_redis", lambda: fake_redis)
    monkeypatch.setattr(ww, "process_workflow_job", lambda _raw: (_ for _ in ()).throw(RuntimeError("boom")))
    stop_event = asyncio.Event()

    async def _stop_soon():
        await asyncio.sleep(0.05)
        stop_event.set()

    stopper = asyncio.create_task(_stop_soon())
    await ww.workflow_worker_loop(stop_event, poll_timeout=0)
    await stopper
    assert len(lists.get(ww.WORKFLOW_PROCESSING_KEY, [])) == 0
    assert len(lists.get(ww.WORKFLOW_DLQ_KEY, [])) == 1
    dlq_record = json.loads(lists[ww.WORKFLOW_DLQ_KEY][0])
    assert "boom" in dlq_record.get("last_error", "")
    assert "boom" in dlq_record.get("dlq_reason", "")


@pytest.mark.asyncio
async def test_workflow_worker_run_worker_initializes_llm_orchestrator(monkeypatch):
    """BUG-02: workflow_worker.run_worker initializes LLMGateway + TaskExecutionOrchestrator."""
    from types import SimpleNamespace
    from app.services import task_execution_orchestrator as teo_mod
    from app.workers import workflow_worker as ww

    fake_gateway = MagicMock()
    closed_calls: list[bool] = []

    async def _fake_aclose():
        closed_calls.append(True)

    fake_gateway.aclose = _fake_aclose

    observed: dict[str, object] = {}

    async def _fake_loop(stop_event, poll_timeout=2):
        orch = teo_mod.get_task_execution_orchestrator(app_state=SimpleNamespace())
        observed["orchestrator"] = orch
        observed["llm_gateway"] = orch.edit_synthesizer._gateway
        stop_event.set()

    monkeypatch.setattr("app.workers.workflow_worker._build_worker_llm_gateway", lambda _r=None: fake_gateway)
    monkeypatch.setattr("app.workers.workflow_worker.get_redis_async", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr("app.workers.workflow_worker.close_redis_async", AsyncMock())
    monkeypatch.setattr("app.workers.workflow_worker.close_redis", lambda: None)
    monkeypatch.setattr("app.workers.workflow_worker.workflow_worker_loop", _fake_loop)
    monkeypatch.setattr(teo_mod, "_default_orchestrator", None)

    await ww.run_worker()

    assert observed.get("llm_gateway") is not None
    assert closed_calls == [True]
    assert teo_mod._default_orchestrator is None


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


