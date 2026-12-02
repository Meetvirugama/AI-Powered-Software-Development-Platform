"""Segment 4.4 TDD Tests: 5-Dimension Verification, AST Checks, Diff Immutability & Blast Radius."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from ai.intelligence.models import (
    FileIntelligenceMetadata,
    GraphEdge,
    GraphNode,
    RepositoryIntelligenceSnapshot,
)
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.task import TaskStatus, TestRunStatus
from app.repositories.task_repository import TaskRepository
from app.schemas.task import TaskCreateRequest, TaskSourceReference
from app.schemas.workspace import WorkspaceCreateRequest
from app.services.git_branch import format_agent_branch_name
from app.services.independent_verifier import IndependentVerifier
from app.services.task_execution_orchestrator import TaskExecutionOrchestrator
from sandbox.workspace_manager import WorkspaceManager


class TestIndependentVerifierFiveDimensions:
    """Verify syntax_ast, diff_immutability, and blast_radius in IndependentVerifier."""

    def test_verify_task_revision_fails_on_ast_syntax_error(self) -> None:
        verifier = IndependentVerifier()
        rev = "a" * 40
        res = verifier.verify_task_revision(
            task_id=uuid4(),
            workspace_revision=rev,
            test_result=None,
            branch_name="agent/task-1234",
            diff_text="diff --git a/app.py b/app.py\n+def broken(:\n+    pass\n",
            changed_files=["app.py"],
            file_contents={"app.py": "def broken(:\n    pass\n"},
        )
        assert res.status == "FAIL"
        ast_check = next(c for c in res.checks if c.name == "syntax_ast")
        assert ast_check.status == "FAILED"
        assert any(f.rule_id == "AST001" and f.blocking for f in res.blocking_findings)

    def test_verify_task_revision_fails_on_diff_immutability_drift(self) -> None:
        verifier = IndependentVerifier()
        rev = "b" * 40
        test_res = SimpleNamespace(
            status="PASSED",
            duration_ms=20,
            workspace_revision=rev,
            test_counts=SimpleNamespace(passed=2, failed=0, errors=0, total=2),
        )
        res = verifier.verify_task_revision(
            task_id=uuid4(),
            workspace_revision=rev,
            test_result=test_res,  # type: ignore[arg-type]
            branch_name="agent/task-abcd",
            diff_text="diff --git a/app.py b/app.py\n+x = 1\n",
            changed_files=["app.py"],
            file_contents={"app.py": "x = 1\n"},
            diff_immutability_passed=False,
        )
        assert res.status == "FAIL"
        imm_check = next(c for c in res.checks if c.name == "diff_immutability")
        assert imm_check.status == "FAILED"

    def test_verify_task_revision_surfaces_high_blast_radius_warning(self) -> None:
        verifier = IndependentVerifier()
        rev = "c" * 40
        test_res = SimpleNamespace(
            status="PASSED",
            duration_ms=20,
            workspace_revision=rev,
            test_counts=SimpleNamespace(passed=2, failed=0, errors=0, total=2),
        )
        impact_report = SimpleNamespace(
            affected_files=[f"backend/app/mod_{i}.py" for i in range(10)],
            impacted_nodes=[],
            risk_level="HIGH",
        )
        res = verifier.verify_task_revision(
            task_id=uuid4(),
            workspace_revision=rev,
            test_result=test_res,  # type: ignore[arg-type]
            branch_name="agent/task-blast",
            diff_text="diff --git a/backend/app/core.py b/backend/app/core.py\n+VALUE = 2\n",
            changed_files=["backend/app/core.py"],
            file_contents={"backend/app/core.py": "VALUE = 2\n"},
            diff_immutability_passed=True,
            impact_report=impact_report,
        )
        assert res.status == "REQUIRES_HUMAN_REVIEW"
        blast_check = next(c for c in res.checks if c.name == "blast_radius")
        assert blast_check.status == "PASSED"
        assert blast_check.findings_count >= 1
        assert any(w.category == "architecture" for w in res.warnings)


def _init_git_workspace(ws_root: Path, branch: str, initial_files: dict[str, str]) -> str:
    ws_root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(ws_root), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ws_root), "config", "user.email", "ci@test.local"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ws_root), "config", "user.name", "CI Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ws_root), "checkout", "-B", branch], check=True, capture_output=True)
    for rel, content in initial_files.items():
        p = ws_root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(ws_root), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ws_root), "commit", "-m", "init"], check=True, capture_output=True)
    proc = subprocess.run(["git", "-C", str(ws_root), "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


class TestOrchestratorFiveDimVerification:
    """Verify run_independent_verification includes AST validation, diff immutability, and blast radius."""

    def test_orchestrator_verification_blocks_syntax_error_and_records_blast_radius(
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
            name="demo-verify5d",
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
                title="Modify shared core",
                description="Update core function cleanly",
                source=TaskSourceReference(type="USER_PROMPT", repository_id=str(db_repo.id), base_revision="a" * 40),
                base_revision="a" * 40,
            ),
        )
        branch = format_agent_branch_name(task.id)
        source_repo = tmp_path / "source_repo"
        head_sha = _init_git_workspace(
            source_repo,
            "main",
            {"backend/app/core.py": "def get_value() -> int:\n    return 1\n"},
        )
        task.base_revision = head_sha
        repo.save_plan(
            task=task,
            summary="Update core value",
            steps=[
                {
                    "step_id": "step-1",
                    "title": "Edit core",
                    "description": "Update get_value",
                    "action_type": "modify",
                    "expected_files": ["backend/app/core.py"],
                }
            ],
            actor_id=test_user.id,
            base_revision=head_sha,
        )
        repo.approve_plan(task=task, plan_version=1, user_id=test_user.id)

        ws_meta = wm.create_workspace(
            WorkspaceCreateRequest(
                task_id=str(task.id),
                repository_id=str(db_repo.id),
                base_revision=head_sha,
                branch_name=branch,
                repository_root=str(source_repo),
            )
        )
        ws_root = wm.get_workspace_path(str(task.id))
        repo.record_workspace(
            task_id=task.id,
            repository_id=db_repo.id,
            task_branch=ws_meta.branch_name,
            base_revision=head_sha,
            workspace_path=str(ws_root),
        )

        # Build intelligence snapshot showing 9 transitive dependent files
        nodes = [
            GraphNode(id="core", type="function", name="get_value", file="backend/app/core.py", start_line=1, end_line=2, importance_score=0.95)
        ] + [
            GraphNode(id=f"caller-{i}", type="function", name=f"caller_{i}", file=f"backend/app/svc_{i}.py", start_line=1, end_line=2, importance_score=0.5)
            for i in range(9)
        ]
        edges = [
            GraphEdge(source=f"caller-{i}", target="core", type="calls")
            for i in range(9)
        ]
        snapshot = RepositoryIntelligenceSnapshot(
            repository_id=str(db_repo.id),
            commit_sha=head_sha,
            files=[
                FileIntelligenceMetadata(id="f-core", path="backend/app/core.py", importance_score=0.95),
                *[
                    FileIntelligenceMetadata(id=f"f-{i}", path=f"backend/app/svc_{i}.py", importance_score=0.5)
                    for i in range(9)
                ],
            ],
            nodes=nodes,
            edges=edges,
        )
        monkeypatch.setattr(orchestrator, "_load_intelligence_snapshot", lambda _rid, _sess: snapshot)

        # Case 1: Broken Python syntax blocks verification even with matching test run
        (ws_root / "backend" / "app" / "core.py").write_text("def get_value(:\n    return 2\n", encoding="utf-8")
        diff_hash_bad = wm.compute_verification_diff_hash(str(task.id), record=False)
        repo.transition_status(task, TaskStatus.WORKSPACE_SETUP, actor_id=test_user.id)
        repo.transition_status(task, TaskStatus.EXECUTING, actor_id=test_user.id)
        repo.transition_status(task, TaskStatus.TESTING, actor_id=test_user.id)
        repo.record_test_run(
            task_id=task.id,
            repository_id=db_repo.id,
            command="pytest",
            status=TestRunStatus.PASSED,
            tests_total=1,
            tests_passed=1,
            tests_failed=0,
            exit_code=0,
            target_revision=f"diff-sha256:{diff_hash_bad}",
        )

        res_bad = orchestrator.run_independent_verification(task=task, task_repo=repo, actor_id=test_user.id)
        assert res_bad.status == "FAIL"
        ast_check_bad = next(c for c in res_bad.checks if c.name == "syntax_ast")
        assert ast_check_bad.status == "FAILED"

        # Case 2: Recover task, fix syntax, re-test, and pass AST + diff_immutability with blast_radius warning
        orchestrator.recover_interrupted_task(task=task, task_repo=repo, actor_id=test_user.id)
        (ws_root / "backend" / "app" / "core.py").write_text("def get_value() -> int:\n    return 2\n", encoding="utf-8")
        diff_hash_ok = wm.compute_verification_diff_hash(str(task.id), record=False)
        repo.record_test_run(
            task_id=task.id,
            repository_id=db_repo.id,
            command="pytest",
            status=TestRunStatus.PASSED,
            tests_total=1,
            tests_passed=1,
            tests_failed=0,
            exit_code=0,
            target_revision=f"diff-sha256:{diff_hash_ok}",
        )
        res_ok = orchestrator.run_independent_verification(task=task, task_repo=repo, actor_id=test_user.id)
        check_names = {c.name: c for c in res_ok.checks}
        assert check_names["syntax_ast"].status == "PASSED"
        assert check_names["diff_immutability"].status == "PASSED"
        assert check_names["blast_radius"].status == "PASSED"
        assert check_names["blast_radius"].findings_count >= 1
        assert res_ok.status == "REQUIRES_HUMAN_REVIEW"
