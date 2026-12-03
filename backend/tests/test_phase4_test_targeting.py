"""TDD test suite for Segment 4.1: Deep TestTargetingEngine (Diff + Impact + Framework) & Two-Phase Sandbox."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

from ai.intelligence.models import (
    FileIntelligenceMetadata,
    GraphEdge,
    GraphNode,
    RepositoryIntelligenceSnapshot,
)
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.repositories.task_repository import TaskRepository
from app.schemas.task import TaskCreateRequest, TaskSourceReference
from app.schemas.workspace import TestOutcomeStatus, WorkspaceCreateRequest, WorkspaceTestExecutionResult
from app.services.task_execution_orchestrator import TaskExecutionOrchestrator
from sandbox.workspace_manager import WorkspaceManager
from scanner.diff_test_mapper import DiffTestMapper


def _build_mixed_workspace(root: Path) -> None:
    (root / "backend" / "app" / "core").mkdir(parents=True)
    (root / "backend" / "app" / "billing").mkdir(parents=True)
    (root / "backend" / "tests").mkdir(parents=True)
    (root / "frontend" / "src" / "components").mkdir(parents=True)
    (root / "frontend" / "src" / "test").mkdir(parents=True)

    (root / "backend" / "app" / "core" / "utils.py").write_text("def clean(x): return x\n", encoding="utf-8")
    (root / "backend" / "app" / "core" / "math_ops.py").write_text("def tax(x): return x * 0.1\n", encoding="utf-8")
    (root / "backend" / "app" / "billing" / "invoice.py").write_text(
        "from backend.app.core.math_ops import tax\ndef total(x): return x + tax(x)\n",
        encoding="utf-8",
    )
    (root / "backend" / "tests" / "test_utils.py").write_text(
        "from backend.app.core.utils import clean\ndef test_clean(): assert clean('a') == 'a'\n",
        encoding="utf-8",
    )
    (root / "backend" / "tests" / "test_auth.py").write_text(
        "# No utils helper needed in this auth test\ndef test_auth(): assert True\n",
        encoding="utf-8",
    )
    (root / "backend" / "tests" / "test_invoice.py").write_text(
        "from backend.app.billing.invoice import total\ndef test_total(): assert total(10) == 11\n",
        encoding="utf-8",
    )
    (root / "frontend" / "package.json").write_text(
        '{"name":"fe","devDependencies":{"vitest":"^4.0.0"}}\n',
        encoding="utf-8",
    )
    (root / "frontend" / "src" / "components" / "Panel.tsx").write_text(
        "export const Panel = () => <div/>;\n",
        encoding="utf-8",
    )
    (root / "frontend" / "src" / "test" / "Panel.test.tsx").write_text(
        "import { Panel } from '../components/Panel';\ntest('ok', () => expect(Panel).toBeDefined());\n",
        encoding="utf-8",
    )


class TestDiffMapperAndTargetingEngine:
    def test_mixed_diff_produces_both_backend_and_frontend_command_plans(self, tmp_path: Path) -> None:
        from scanner.test_targeting_engine import TestTargetingEngine

        _build_mixed_workspace(tmp_path)
        mapper = DiffTestMapper(tmp_path)
        diff_res = mapper.map_changed_files(["backend/app/core/utils.py", "frontend/src/components/Panel.tsx"])
        assert len(diff_res.command_plans) == 2
        frameworks = {p.framework for p in diff_res.command_plans}
        assert frameworks == {"pytest", "vitest"}

        engine = TestTargetingEngine(tmp_path)
        plan = engine.plan_for_changed_files(["backend/app/core/utils.py", "frontend/src/components/Panel.tsx"])
        plan_fws = {p.framework for p in plan.command_plans}
        assert plan_fws == {"pytest", "vitest"}
        py_plan = next(p for p in plan.command_plans if p.framework == "pytest")
        fe_plan = next(p for p in plan.command_plans if p.framework == "vitest")
        assert "backend/tests/test_utils.py" in py_plan.test_files
        assert "backend/tests/test_auth.py" not in py_plan.test_files
        assert "frontend/src/test/Panel.test.tsx" in fe_plan.test_files

    def test_impact_graph_expands_targeted_tests_to_downstream_callers(self, tmp_path: Path) -> None:
        from scanner.test_targeting_engine import TestTargetingEngine

        _build_mixed_workspace(tmp_path)
        snap = RepositoryIntelligenceSnapshot(
            repository_id="repo-1",
            commit_sha="a" * 40,
            files=[
                FileIntelligenceMetadata(id="f1", path="backend/app/core/math_ops.py", importance_score=0.9),
                FileIntelligenceMetadata(id="f2", path="backend/app/billing/invoice.py", importance_score=0.8),
            ],
            nodes=[
                GraphNode(id="n1", type="function", name="tax", file="backend/app/core/math_ops.py", start_line=1, end_line=1, importance_score=0.9),
                GraphNode(id="n2", type="function", name="total", file="backend/app/billing/invoice.py", start_line=1, end_line=2, importance_score=0.8),
            ],
            edges=[
                GraphEdge(source="n2", target="n1", type="calls"),
            ],
        )

        engine = TestTargetingEngine(tmp_path, intelligence_snapshot=snap)
        plan = engine.plan_for_changed_files(["backend/app/core/math_ops.py"])
        assert "backend/app/billing/invoice.py" in plan.impacted_files
        assert plan.impact_risk_score > 0.0
        assert any("backend/tests/test_invoice.py" in p.test_files for p in plan.command_plans)


class TestOrchestratorDiffTargetingAndTwoPhase:
    def test_orchestrator_runs_targeted_diff_tests_and_two_phase_install(
        self, db_session, test_user, tmp_path: Path, monkeypatch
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
            name="demo-targeting",
            default_branch="main",
            sync_status=SyncStatus.SYNCED,
        )
        db_session.add(db_repo)
        db_session.commit()

        wm = WorkspaceManager(base_workspaces_dir=tmp_path / "workspaces")
        fake_backend = MagicMock()
        fake_backend.backend_type = "container"
        fake_backend.execute.return_value = SimpleNamespace(
            success=True,
            exit_code=0,
            stdout="ok",
            stderr="",
            command="python",
            arguments=[],
            duration_ms=10.0,
            sandbox_status="PHASE_A_DEPENDENCY_INSTALL",
            model_dump=lambda: {"success": True},
        )
        wm.test_runner._command_runner.backend = fake_backend

        orchestrator = TaskExecutionOrchestrator(workspace_manager=wm)
        repo = TaskRepository(db_session)
        task = repo.create_task(
            user_id=test_user.id,
            intake=TaskCreateRequest(
                repository_id=db_repo.id,
                title="Modify utils",
                description="Update utils",
                source=TaskSourceReference(type="USER_PROMPT", repository_id=str(db_repo.id), base_revision="a" * 40),
                base_revision="a" * 40,
            ),
        )
        repo.save_plan(
            task=task,
            summary="Update utils",
            steps=[{"step_id": "step-1", "title": "Edit utils", "action_type": "edit", "expected_files": ["backend/app/core/utils.py"]}],
            actor_id=test_user.id,
        )
        repo.approve_plan(
            task=task,
            plan_version=1,
            user_id=test_user.id,
        )

        ws_meta = wm.create_workspace(WorkspaceCreateRequest(task_id=str(task.id), repository_id=str(db_repo.id), base_revision="a" * 40))
        ws_root = wm.get_workspace_path(str(task.id))
        repo.record_workspace(
            task_id=task.id,
            repository_id=db_repo.id,
            task_branch=ws_meta.branch_name,
            base_revision="a" * 40,
            workspace_path=str(ws_root),
        )
        _build_mixed_workspace(ws_root)
        (ws_root / "requirements.txt").write_text("pytest==8.0.0\n", encoding="utf-8")

        # Simulate diff reporting backend/app/core/utils.py as modified
        monkeypatch.setattr(
            wm,
            "get_workspace_diff",
            lambda _tid, base_revision=None: SimpleNamespace(
                files=[SimpleNamespace(file_path="backend/app/core/utils.py")],
                raw_diff="diff --git a/backend/app/core/utils.py b/backend/app/core/utils.py\n+x = 1\n",
            ),
        )

        captured_requests = []

        def fake_run_tests(req):
            captured_requests.append(req)
            return WorkspaceTestExecutionResult(
                task_id=str(task.id),
                success=True,
                status=TestOutcomeStatus.PASSED,
                framework=req.framework or "pytest",
                command="pytest",
                arguments=list(req.arguments or []),
                exit_code=0,
                passed_count=1,
                total_count=1,
                stdout="1 passed in 0.05s",
                stderr="",
                duration_ms=50.0,
            )

        monkeypatch.setattr(wm, "run_tests", fake_run_tests)
        res = orchestrator.execute_task_tests(task, repo, actor_id=test_user.id)

        assert res.success is True
        assert fake_backend.execute.called, "Phase A TwoPhaseExecutionService install should run for container backend"
        assert len(captured_requests) == 1
        assert captured_requests[0].test_path == "backend/tests/test_utils.py"
