"""Segment 5.1 TDD Tests: Pre-PR Per-File Rollback & Verification Invalidation."""

from __future__ import annotations

import subprocess
from pathlib import Path
from uuid import uuid4

import pytest

from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.task import TaskStatus, TestRunStatus
from app.repositories.task_repository import TaskRepository
from app.schemas.task import TaskCreateRequest, TaskSourceReference
from app.schemas.workspace import WorkspaceCreateRequest
from app.services.git_branch import format_agent_branch_name
from app.services.task_execution_orchestrator import TaskExecutionOrchestrator
from sandbox.exceptions import WorkspacePathEscapeError
from sandbox.workspace_manager import WorkspaceManager


def _init_git_repo(repo_dir: Path, initial_files: dict[str, str]) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo_dir), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "ci@test.local"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "CI Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "checkout", "-B", "main"], check=True, capture_output=True)
    for rel, content in initial_files.items():
        p = repo_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "initial commit"], check=True, capture_output=True)
    proc = subprocess.run(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    return proc.stdout.strip()


class TestWorkspaceManagerRevertFile:
    """Verify git-backed file revert for modified & newly added files and path traversal rejection."""

    def test_revert_modified_and_added_files_and_reject_traversal(self, tmp_path: Path) -> None:
        source_repo = tmp_path / "src_repo"
        head_sha = _init_git_repo(
            source_repo,
            {
                "src/app.py": "VALUE = 1\n",
                "src/extra.py": "EXTRA = 'original'\n",
            },
        )
        wm = WorkspaceManager(base_workspaces_dir=tmp_path / "workspaces")
        meta = wm.create_workspace(
            WorkspaceCreateRequest(
                task_id="task-revert-1",
                repository_id="repo-1",
                base_revision=head_sha,
                branch_name="agent/task-revert-1",
                repository_root=str(source_repo),
            )
        )
        ws_root = Path(meta.workspace_path)

        # Modify tracked file and create new untracked/added file
        (ws_root / "src" / "app.py").write_text("VALUE = 99\n", encoding="utf-8")
        (ws_root / "src" / "extra.py").write_text("EXTRA = 'changed'\n", encoding="utf-8")
        (ws_root / "src" / "new_file.py").write_text("NEW = True\n", encoding="utf-8")
        meta.verification_diff_hash = "deadbeef"
        wm._save_metadata_file(meta)

        assert wm.revert_file("task-revert-1", "src/extra.py") is True
        assert (ws_root / "src" / "extra.py").read_text(encoding="utf-8") == "EXTRA = 'original'\n"
        # Untouched modified file remains changed
        assert (ws_root / "src" / "app.py").read_text(encoding="utf-8") == "VALUE = 99\n"
        # Verification diff hash must be cleared after mutation
        assert wm.get_workspace("task-revert-1").verification_diff_hash is None

        # Reverting newly added file removes it completely
        assert wm.revert_file("task-revert-1", "src/new_file.py") is True
        assert not (ws_root / "src" / "new_file.py").exists()

        # Traversal path rejected
        with pytest.raises((WorkspacePathEscapeError, ValueError)):
            wm.revert_file("task-revert-1", "../../etc/passwd")


class TestRevertFileAPIRoutes:
    """Verify POST /api/v1/tasks/{task_id}/workspace/revert-file invalidates verification cleanly."""

    def test_revert_file_invalidates_verification_and_blocks_publication_until_reverified(
        self, client, db_session, test_user, auth_headers, tmp_path: Path, monkeypatch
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
            name="demo-rollback",
            default_branch="main",
            sync_status=SyncStatus.SYNCED,
        )
        db_session.add(db_repo)
        db_session.commit()

        source_repo = tmp_path / "source_repo"
        head_sha = _init_git_repo(
            source_repo,
            {
                "src/main.py": "def run():\n    return 1\n",
                "src/extra.py": "FLAG = False\n",
            },
        )
        wm = WorkspaceManager(base_workspaces_dir=tmp_path / "workspaces")
        orchestrator = TaskExecutionOrchestrator(workspace_manager=wm)
        monkeypatch.setattr(client.app.state, "task_execution_orchestrator", orchestrator, raising=False)

        task_repo = TaskRepository(db_session)
        task = task_repo.create_task(
            user_id=test_user.id,
            intake=TaskCreateRequest(
                repository_id=db_repo.id,
                title="Update main and extra",
                description="Test selective rollback",
                source=TaskSourceReference(type="USER_PROMPT", repository_id=str(db_repo.id), base_revision=head_sha),
                base_revision=head_sha,
            ),
        )
        task_repo.save_plan(
            task=task,
            summary="Update main and extra",
            steps=[
                {
                    "step_id": "step-1",
                    "title": "Edit files",
                    "description": "Edit main and extra",
                    "action_type": "modify",
                    "expected_files": ["src/main.py", "src/extra.py"],
                }
            ],
            actor_id=test_user.id,
            base_revision=head_sha,
        )
        task_repo.approve_plan(task=task, plan_version=1, user_id=test_user.id)

        branch = format_agent_branch_name(task.id)
        ws_meta = wm.create_workspace(
            WorkspaceCreateRequest(
                task_id=str(task.id),
                repository_id=str(db_repo.id),
                base_revision=head_sha,
                branch_name=branch,
                repository_root=str(source_repo),
            )
        )
        ws_root = Path(ws_meta.workspace_path)
        task_repo.record_workspace(
            task_id=task.id,
            repository_id=db_repo.id,
            task_branch=ws_meta.branch_name,
            base_revision=head_sha,
            workspace_path=str(ws_root),
        )

        # Modify both files, record passing tests, and run independent verification (commits & moves to READY_FOR_PUBLICATION)
        (ws_root / "src" / "main.py").write_text("def run():\n    return 2\n", encoding="utf-8")
        (ws_root / "src" / "extra.py").write_text("FLAG = True\n", encoding="utf-8")
        diff_hash = wm.compute_verification_diff_hash(str(task.id), record=False)

        task_repo.transition_status(task, TaskStatus.WORKSPACE_SETUP, actor_id=test_user.id)
        task_repo.transition_status(task, TaskStatus.EXECUTING, actor_id=test_user.id)
        task_repo.transition_status(task, TaskStatus.TESTING, actor_id=test_user.id)
        task_repo.record_test_run(
            task_id=task.id,
            repository_id=db_repo.id,
            command="pytest",
            status=TestRunStatus.PASSED,
            tests_total=2,
            tests_passed=2,
            tests_failed=0,
            exit_code=0,
            target_revision=f"diff-sha256:{diff_hash}",
        )
        ver_res = orchestrator.run_independent_verification(task=task, task_repo=task_repo, actor_id=test_user.id)
        assert ver_res.status in ("PASS", "REQUIRES_HUMAN_REVIEW")
        assert TaskStatus(task.status) == TaskStatus.READY_FOR_PUBLICATION

        # Revert ONLY src/extra.py via HTTP endpoint
        resp = client.post(
            f"/api/v1/tasks/{task.id}/workspace/revert-file",
            json={"file_path": "src/extra.py"},
            headers=auth_headers,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["reverted"] is True
        assert body["file_path"] == "src/extra.py"
        assert body["verification_invalidated"] is True
        assert body["status"] != TaskStatus.READY_FOR_PUBLICATION.value

        # src/extra.py restored to original base content; src/main.py stays changed
        assert (ws_root / "src" / "extra.py").read_text(encoding="utf-8") == "FLAG = False\n"
        assert (ws_root / "src" / "main.py").read_text(encoding="utf-8") == "def run():\n    return 2\n"
        # Remaining diff shows only src/main.py
        live_diff = wm.get_workspace_diff(str(task.id), base_revision=head_sha)
        assert [f.file_path for f in live_diff.files] == ["src/main.py"]

        # Stale publication authorization must now fail (409) because verification was invalidated
        pub_resp = client.post(
            f"/api/v1/tasks/{task.id}/authorize-publication",
            json={"head_sha": ver_res.verified_revision},
            headers=auth_headers,
        )
        assert pub_resp.status_code == 409

        # Revert blocked on terminal DRAFT_PR_CREATED task
        task.status = TaskStatus.DRAFT_PR_CREATED.value
        db_session.commit()
        pr_resp = client.post(
            f"/api/v1/tasks/{task.id}/workspace/revert-file",
            json={"file_path": "src/main.py"},
            headers=auth_headers,
        )
        assert pr_resp.status_code == 409
