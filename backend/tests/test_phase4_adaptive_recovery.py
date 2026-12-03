"""Segment 4.3 TDD Tests: Autonomous Bounded Replanning, Preflight & Checkpoint Recovery."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ai.context.task_context import TaskContextManifest
from ai.services.execution_budget_manager import ExecutionBudget, ExecutionBudgetManager
from ai.services.execution_checkpoint_manager import ExecutionCheckpointManager
from ai.services.execution_recovery import ExecutionRecoveryService
from ai.services.plan_replanner import PlanReplanner
from app.core.errors import APIError
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.task import TaskStatus
from app.repositories.task_repository import TaskRepository
from app.schemas.plan import PlanStep, StructuredPlan
from app.schemas.task import TaskCreateRequest, TaskSourceReference
from app.services.task_execution_orchestrator import TaskExecutionOrchestrator
from sandbox.workspace_manager import WorkspaceManager
from scanner.workspace_preflight import WorkspaceBaseValidator


class TestWorkspacePreflightUpgrades:
    """Verify Vitest/language detection and resource_limits_checked in WorkspaceBaseValidator."""

    def test_detects_typescript_vitest_and_resource_limits(self, tmp_path: Path) -> None:
        ws = tmp_path / "frontend_ws"
        (ws / "src").mkdir(parents=True)
        (ws / "tsconfig.json").write_text('{"compilerOptions": {}}', encoding="utf-8")
        (ws / "vitest.config.ts").write_text("export default {};\n", encoding="utf-8")
        (ws / "package.json").write_text(
            json.dumps({"devDependencies": {"vitest": "^2.0.0"}}),
            encoding="utf-8",
        )
        (ws / "src" / "App.tsx").write_text("export const App = () => null;\n", encoding="utf-8")

        res = WorkspaceBaseValidator().validate_preflight(
            workspace_path=ws,
            base_revision="a" * 40,
            target_files=["src/App.tsx"],
        )
        assert res.is_valid is True
        assert res.primary_language == "typescript"
        assert res.test_framework == "vitest"
        assert res.resource_limits_checked is True

    def test_detects_python_language(self, tmp_path: Path) -> None:
        ws = tmp_path / "python_ws"
        (ws / "backend").mkdir(parents=True)
        (ws / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
        (ws / "backend" / "app.py").write_text("x = 1\n", encoding="utf-8")

        res = WorkspaceBaseValidator().validate_preflight(
            workspace_path=ws,
            base_revision="b" * 40,
            target_files=["backend/app.py"],
        )
        assert res.is_valid is True
        assert res.primary_language == "python"
        assert res.test_framework == "pytest"
        assert res.resource_limits_checked is True


class TestPlanReplannerAndScopeExpansion:
    """Verify PlanReplanner activates LLMGateway when present and ExecutionRecoveryService guards scope expansion."""

    def test_llm_gateway_guided_replan_preserves_provenance(self) -> None:
        class _ReplanGateway:
            def __init__(self) -> None:
                self.called = False

            async def generate(self, req):
                self.called = True
                return SimpleNamespace(
                    content=json.dumps(
                        {
                            "title": "Repair service guard",
                            "description": "Handle None edge case cleanly in backend/app/svc.py",
                            "expected_files": ["backend/app/svc.py"],
                            "verification": ["pytest backend/tests/test_svc.py"],
                        }
                    )
                )

        gw = _ReplanGateway()
        replanner = PlanReplanner(llm_gateway=gw)
        plan = StructuredPlan(
            summary="Update svc",
            problem_statement="Fix null check",
            expected_files_to_modify=["backend/app/svc.py"],
            steps=[
                PlanStep(
                    step_id="step-1",
                    title="Inspect",
                    description="Inspect svc",
                    action_type="inspect",
                    expected_files=["backend/app/svc.py"],
                ),
                PlanStep(
                    step_id="step-2",
                    title="Edit svc",
                    description="Edit svc",
                    action_type="modify",
                    expected_files=["backend/app/svc.py"],
                    depends_on=["step-1"],
                ),
            ],
        )
        ctx = TaskContextManifest(
            snapshot_id="snap-1",
            commit_sha="a" * 40,
            target_files=["backend/app/svc.py"],
        )
        revised = replanner.replan_from_failure(
            task=SimpleNamespace(title="Update svc", description="Fix null check"),  # type: ignore[arg-type]
            original_plan=plan,
            failed_step_id="step-2",
            failure_reason="TypeError on None",
            completed_step_ids=["step-1"],
            context=ctx,
        )
        assert gw.called is True
        rec_step = next(s for s in revised.steps if s.step_id.startswith("recovery_"))
        assert rec_step.title == "Repair service guard"
        assert rec_step.provenance is not None

    def test_scope_expansion_detected_from_proposed_or_llm_files(self) -> None:
        class _ScopeExpandingGateway:
            async def generate(self, _req):
                return SimpleNamespace(
                    content=json.dumps(
                        {
                            "title": "Add DB migration",
                            "description": "Modify unapproved migration file",
                            "expected_files": ["backend/migrations/099_new.py"],
                            "verification": ["alembic check"],
                        }
                    )
                )

        recovery = ExecutionRecoveryService(replanner=PlanReplanner(llm_gateway=_ScopeExpandingGateway()))
        ckpt_mgr = ExecutionCheckpointManager()
        budget_mgr = ExecutionBudgetManager(ExecutionBudget(max_steps=10))
        plan = StructuredPlan(
            summary="Edit API handler",
            expected_files_to_modify=["backend/app/api/routes.py"],
            steps=[
                PlanStep(
                    step_id="step-1",
                    title="Edit route",
                    description="Update handler",
                    action_type="modify",
                    expected_files=["backend/app/api/routes.py"],
                )
            ],
        )

        outcome = recovery.handle_step_failure(
            task_id="task-scope",
            failed_step_id="step-1",
            failure_reason="Schema column missing",
            original_plan=plan,
            checkpoint_manager=ckpt_mgr,
            budget_manager=budget_mgr,
        )
        assert outcome.action == "REQUIRES_APPROVAL"
        assert outcome.requires_human_approval is True
        assert "backend/migrations/099_new.py" in outcome.scope_expanded_files


class TestOrchestratorCheckpointRecoveryIntegration:
    """Verify orchestrator runs preflight and triggers adaptive replanning from saved checkpoints."""

    def test_orchestrator_recovers_failed_step_using_checkpoint_without_rerunning_completed_steps(
        self, db_session, test_user, tmp_path: Path
    ) -> None:
        inst = GitHubInstallation(
            id=uuid4(),
            user_id=test_user.id,
            installation_id=f"inst_{uuid4().hex[:8]}",
            account_login=test_user.login,
            permissions={"contents": "write", "pull_requests": "write"},
        )
        db_session.add(inst)
        db_session.flush()

        db_repo = Repository(
            id=uuid4(),
            user_id=test_user.id,
            installation_id=inst.id,
            github_repo_id=f"repo_{uuid4().hex[:8]}",
            owner=test_user.login,
            name="demo-recovery",
            default_branch="main",
            sync_status=SyncStatus.SYNCED,
        )
        db_session.add(db_repo)
        db_session.commit()

        wm = WorkspaceManager(base_workspaces_dir=tmp_path / "workspaces")
        orchestrator = TaskExecutionOrchestrator(workspace_manager=wm)
        repo = TaskRepository(db_session)

        task = repo.create_task(
            user_id=test_user.id,
            intake=TaskCreateRequest(
                repository_id=db_repo.id,
                title="Multi-step task",
                description="Step 1 passes, step 2 recovers",
                source=TaskSourceReference(type="USER_PROMPT", repository_id=str(db_repo.id), base_revision="a" * 40),
                base_revision="a" * 40,
            ),
        )
        repo.save_plan(
            task=task,
            summary="Two step implementation",
            steps=[
                {"step_id": "step-1", "title": "Inspect", "description": "Inspect file", "action_type": "inspect", "expected_files": ["src/a.py"]},
                {"step_id": "step-2", "title": "Modify", "description": "Edit file", "action_type": "modify", "expected_files": ["src/a.py"], "depends_on": ["step-1"]},
            ],
            actor_id=test_user.id,
        )
        repo.approve_plan(task=task, plan_version=1, user_id=test_user.id)

        from app.schemas.workspace import WorkspaceCreateRequest
        from app.services.git_branch import format_agent_branch_name

        ws_meta = wm.create_workspace(
            WorkspaceCreateRequest(
                task_id=str(task.id),
                repository_id=str(db_repo.id),
                base_revision="a" * 40,
                branch_name=format_agent_branch_name(task.id),
            )
        )
        ws_root = wm.get_workspace_path(str(task.id))
        (ws_root / "src").mkdir(parents=True, exist_ok=True)
        (ws_root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
        repo.record_workspace(
            task_id=task.id,
            repository_id=db_repo.id,
            task_branch=ws_meta.branch_name,
            base_revision="a" * 40,
            workspace_path=str(ws_root),
        )

        executed_steps_log: list[list[str]] = []

        from ai.services.agent_execution_loop import AgentExecutionResult, StepExecutionRecord, StepExecutionStatus

        def fake_execute_plan(*, task_id: str, plan, step_payloads=None, **_kwargs):
            step_ids = [getattr(s, "step_id", s.get("step_id")) if isinstance(s, dict) else s.step_id for s in plan]
            executed_steps_log.append(step_ids)
            if len(executed_steps_log) == 1:
                return AgentExecutionResult(
                    task_id=task_id,
                    status=StepExecutionStatus.FAILED,
                    error_message="Step 2 failed temporarily",
                    steps_executed=[
                        StepExecutionRecord(step_id="step-1", action_type="inspect", status=StepExecutionStatus.COMPLETED, target_files=["src/a.py"]),
                        StepExecutionRecord(step_id="step-2", action_type="modify", status=StepExecutionStatus.FAILED, target_files=["src/a.py"], error_message="Transient edit mismatch"),
                    ],
                )
            return AgentExecutionResult(
                task_id=task_id,
                status=StepExecutionStatus.COMPLETED,
                steps_executed=[
                    StepExecutionRecord(step_id=step_ids[0], action_type="modify", status=StepExecutionStatus.COMPLETED, target_files=["src/a.py"]),
                ],
            )

        orchestrator.execution_loop.execute_plan = fake_execute_plan  # type: ignore[method-assign]
        updated_task, _meta, exec_res = orchestrator.start_task_execution(
            task=task,
            task_repo=repo,
            actor_id=test_user.id,
            run_steps=True,
        )

        assert exec_res is not None
        assert exec_res.status == StepExecutionStatus.COMPLETED
        assert len(executed_steps_log) == 2
        # Step 1 was checkpointed and skipped on the adaptive replan pass
        assert "step-1" not in executed_steps_log[1]
        assert any(sid.startswith("recovery_") for sid in executed_steps_log[1])
        assert TaskStatus(updated_task.status) == TaskStatus.EXECUTING
        events = repo.list_events(task.id)
        assert any(ev.event_type == "ADAPTIVE_REPLAN_TRIGGERED" for ev in events)

    def test_orchestrator_preflight_blocks_traversal_target_files(
        self, db_session, test_user, tmp_path: Path
    ) -> None:
        inst = GitHubInstallation(
            id=uuid4(),
            user_id=test_user.id,
            installation_id=f"inst_{uuid4().hex[:8]}",
            account_login=test_user.login,
            permissions={"contents": "write", "pull_requests": "write"},
        )
        db_session.add(inst)
        db_session.flush()

        db_repo = Repository(
            id=uuid4(),
            user_id=test_user.id,
            installation_id=inst.id,
            github_repo_id=f"repo_{uuid4().hex[:8]}",
            owner=test_user.login,
            name="demo-preflight",
            default_branch="main",
            sync_status=SyncStatus.SYNCED,
        )
        db_session.add(db_repo)
        db_session.commit()

        wm = WorkspaceManager(base_workspaces_dir=tmp_path / "workspaces")
        orchestrator = TaskExecutionOrchestrator(workspace_manager=wm)
        repo = TaskRepository(db_session)

        task = repo.create_task(
            user_id=test_user.id,
            intake=TaskCreateRequest(
                repository_id=db_repo.id,
                title="Unsafe target path task",
                description="Test traversal preflight",
                source=TaskSourceReference(type="USER_PROMPT", repository_id=str(db_repo.id), base_revision="a" * 40),
                base_revision="a" * 40,
            ),
        )
        repo.save_plan(
            task=task,
            summary="Safe-looking plan before mutation",
            steps=[
                {"step_id": "step-1", "title": "Edit", "description": "Edit file", "action_type": "modify", "expected_files": ["src/app.py"]},
            ],
            actor_id=test_user.id,
        )
        repo.approve_plan(task=task, plan_version=1, user_id=test_user.id)

        from app.schemas.workspace import WorkspaceCreateRequest
        from app.services.git_branch import format_agent_branch_name

        ws_meta = wm.create_workspace(
            WorkspaceCreateRequest(
                task_id=str(task.id),
                repository_id=str(db_repo.id),
                base_revision="a" * 40,
                branch_name=format_agent_branch_name(task.id),
            )
        )
        ws_root = wm.get_workspace_path(str(task.id))
        repo.record_workspace(
            task_id=task.id,
            repository_id=db_repo.id,
            task_branch=ws_meta.branch_name,
            base_revision="a" * 40,
            workspace_path=str(ws_root),
        )
        # Mutate approved plan expected_files in DB to simulate tampered/unsafe target path
        approved_plan = repo.get_approved_plan(task.id)
        approved_plan.expected_files = ["../../etc/passwd"]
        db_session.commit()

        with pytest.raises(APIError, match="preflight"):
            orchestrator.start_task_execution(
                task=task,
                task_repo=repo,
                actor_id=test_user.id,
                run_steps=True,
            )
        assert TaskStatus(task.status) == TaskStatus.FAILED
