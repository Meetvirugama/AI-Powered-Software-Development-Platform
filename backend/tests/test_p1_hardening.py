"""TDD tests for Phase 1.3 hardening: Runner, RunnerClient, WorkspaceManager, and ProvenanceAuditLogger."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from ai.security.provenance_audit import ProvenanceAuditEventType, ProvenanceAuditLogger
from app.schemas.workspace import (
    WorkspaceCommandResult,
    WorkspaceCreateRequest,
    WorkspaceExecutionEventType,
    WorkspaceMetadata,
    WorkspaceStatus,
)
from runner.main import create_runner_app
from sandbox.exceptions import SandboxSecurityError
from sandbox.runner_client import RunnerClient
from sandbox.workspace_manager import WorkspaceManager


def test_runner_rejects_disallowed_command_before_backend_execute(tmp_path: Path, monkeypatch):
    """P1.3: runner /exec must enforce WorkspaceCommandRunner allowlist even for mocked backends."""
    monkeypatch.setenv("RUNNER_AUTH_SECRET", "test-secret-123")
    from app.core.config import settings

    monkeypatch.setattr(settings, "runner_auth_secret", "test-secret-123")
    monkeypatch.setattr(settings, "task_workspace_root", str(tmp_path))

    mock_backend = MagicMock()
    mock_backend.backend_type = "container"
    app = create_runner_app(backend=mock_backend)
    client = TestClient(app)

    resp = client.post(
        "/internal/v1/workspaces/t-123/exec",
        json={"command": "curl", "arguments": ["https://evil.example"], "timeout_seconds": 10},
        headers={"X-Runner-Token": "test-secret-123"},
    )
    assert resp.status_code == 400
    mock_backend.execute.assert_not_called()


def test_runner_accepts_worktree_git_file_and_hashed_task_dir(tmp_path: Path, monkeypatch):
    """P1.3: runner /exec accepts task-{slug}-{hash} dirs where .git is a worktree pointer file."""
    from app.core.config import settings
    from app.services.git_branch import format_agent_branch_name
    import hashlib

    task_id = "abc-123"
    raw_slug = task_id
    cleaned_short = format_agent_branch_name(raw_slug).replace("agent/task-", "")
    task_hash = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:8]
    ws_dir = tmp_path / f"task-{cleaned_short}-{task_hash}"
    ws_dir.mkdir(parents=True)
    # Worktree pointer file (not a directory)
    (ws_dir / ".git").write_text("gitdir: /tmp/repo/.git/worktrees/ws\n", encoding="utf-8")

    monkeypatch.setattr(settings, "runner_auth_secret", "test-secret-123")
    monkeypatch.setattr(settings, "task_workspace_root", str(tmp_path))

    mock_backend = MagicMock()
    mock_backend.backend_type = "container"
    mock_backend.execute.return_value = WorkspaceCommandResult(
        success=True,
        command="pytest",
        arguments=["-q"],
        exit_code=0,
        stdout="ok",
        stderr="",
        duration_ms=5.0,
    )
    app = create_runner_app(backend=mock_backend)
    client = TestClient(app)

    resp = client.post(
        f"/internal/v1/workspaces/{task_id}/exec",
        json={"command": "pytest", "arguments": ["-q"], "cwd": str(ws_dir), "timeout_seconds": 10},
        headers={"X-Runner-Token": "test-secret-123"},
    )
    assert resp.status_code == 200
    mock_backend.execute.assert_called_once()


def test_runner_client_fails_closed_in_production_without_config(monkeypatch):
    """P1.3: RunnerClient must raise SandboxSecurityError in production if URL or secret is missing."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "runner_base_url", None)
    monkeypatch.setattr(settings, "runner_auth_secret", "")

    with pytest.raises(SandboxSecurityError):
        RunnerClient()


def test_workspace_manager_persists_failed_metadata_on_fail_execution(tmp_path: Path):
    """P1.3: fail_execution() must persist FAILED status to sidecar metadata on disk."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("hi\n", encoding="utf-8")

    ws_root = tmp_path / "workspaces"
    mgr = WorkspaceManager(base_workspaces_dir=ws_root)
    meta = mgr.create_workspace(
        WorkspaceCreateRequest(
            task_id="task-fail-persist",
            repository_id="repo-1",
            base_revision="a" * 40,
            repository_root=str(repo),
        )
    )

    mgr.fail_execution("task-fail-persist", "boom error")
    sidecar = Path(meta.workspace_path).with_name(f".{Path(meta.workspace_path).name}.metadata.json")
    assert sidecar.exists()
    persisted = json.loads(sidecar.read_text(encoding="utf-8"))
    assert persisted["status"] == WorkspaceStatus.FAILED.value
    assert "boom error" in (persisted.get("error_message") or "")


def test_workspace_manager_orphan_cleanup_uses_canonical_meta_task_id(tmp_path: Path):
    """P1.3: cleanup_orphaned_workspaces reports canonical meta.task_id rather than dir suffix."""
    ws_root = tmp_path / "workspaces"
    ws_root.mkdir(parents=True)
    ws_dir = ws_root / "task-my-slug-deadbeef"
    ws_dir.mkdir()
    old_ts = time.time() - 7200
    os.utime(ws_dir, (old_ts, old_ts))

    meta = WorkspaceMetadata(
        workspace_id="ws-canonical",
        task_id="real-task-uuid-999",
        repository_id="repo-1",
        base_revision="a" * 40,
        branch_name="agent/task-my-slug-deadbeef",
        workspace_path=str(ws_dir),
        status=WorkspaceStatus.FAILED,
    )
    sidecar = ws_dir.with_name(f".{ws_dir.name}.metadata.json")
    sidecar.write_text(meta.model_dump_json(), encoding="utf-8")

    mgr = WorkspaceManager(base_workspaces_dir=ws_root)
    res = mgr.cleanup_orphaned_workspaces(max_age_seconds=60, dry_run=False)
    assert res.cleaned_task_ids == ["real-task-uuid-999"]


def test_workspace_manager_bounds_in_memory_maps(tmp_path: Path):
    """P1.3: WorkspaceManager bounds _workspaces, _timeline, and _task_locks."""
    mgr = WorkspaceManager(base_workspaces_dir=tmp_path, max_cached_workspaces=10)
    for i in range(25):
        tid = f"t-{i}"
        mgr._record_workspace_meta(
            tid,
            WorkspaceMetadata(
                workspace_id=f"ws-{i}",
                task_id=tid,
                repository_id="repo-1",
                base_revision="a" * 40,
                branch_name=f"agent/{tid}",
                workspace_path=str(tmp_path / f"task-{tid}"),
                status=WorkspaceStatus.CLEANED,
            ),
        )
        mgr.record_timeline_event(tid, WorkspaceExecutionEventType.EXECUTION_STOPPED, "done")
        mgr.get_task_lock(tid)

    assert len(mgr._workspaces) <= 10
    assert len(mgr._timeline) <= 10
    assert len(mgr._task_locks) <= 10


def test_provenance_audit_logger_is_bounded():
    """P1.3: ProvenanceAuditLogger retains at most max_events events."""
    audit = ProvenanceAuditLogger(max_events=120)
    for i in range(250):
        audit.record_event(
            event_type=ProvenanceAuditEventType.EXECUTION_COMPLETED,
            task_id=f"task-{i}",
            policy_decision="ALLOW",
        )
    events = audit.get_events()
    assert len(events) == 120
    assert events[-1].task_id == "task-249"


def test_tool_router_reuses_shared_executor_and_truncates_dict_json_safely():
    """P1.4: ToolRouter reuses a shared bounded ThreadPoolExecutor and keeps truncated dict JSON-structured."""
    from enum import Enum
    from types import SimpleNamespace
    from agent.tools.models import ToolDefinition, ToolRequest
    from agent.tools.router import ToolRouter

    class _Decision(Enum):
        ALLOW = "ALLOW"

    allow_engine = SimpleNamespace(check=lambda *_a, **_k: _Decision.ALLOW)
    router = ToolRouter(
        policy_engine=allow_engine,
        policy_context_factory=lambda state, req: {},
        max_output_chars=120,
    )
    shared_executor = getattr(router, "_executor", None)
    assert shared_executor is not None

    defn = ToolDefinition(
        name="big_echo",
        description="Echo large payload",
        input_schema={"type": "object", "properties": {"payload": {"type": "string"}}, "required": ["payload"]},
        risk_tier="low",
        timeout_s=5.0,
    )
    router.register(defn, lambda req, ctx: {"ok": True, "payload": req.arguments["payload"]})

    res1 = router.route(ToolRequest(tool_name="big_echo", arguments={"payload": "x" * 500}))
    assert res1.success is True
    assert isinstance(res1.output, dict)
    assert res1.output.get("_truncated") is True
    assert getattr(router, "_executor", None) is shared_executor


def test_diff_verifier_streams_untracked_files_without_mutating_git_index(tmp_path: Path):
    """P1.4: WorkspaceDiffVerifier must not mutate .git/index with `git add -N` while still diffing untracked files."""
    import subprocess
    from sandbox.diff_verifier import WorkspaceDiffVerifier

    repo = tmp_path / "ws"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Dev"], check=True, capture_output=True)
    (repo / "tracked.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "tracked.py"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

    index_before = (repo / ".git" / "index").read_bytes()
    (repo / "new_untracked.py").write_text("def added():\n    return 42\n", encoding="utf-8")

    verifier = WorkspaceDiffVerifier()
    diff_text = verifier._run_git_diff(repo, "HEAD")

    index_after = (repo / ".git" / "index").read_bytes()
    assert index_before == index_after
    assert "new_untracked.py" in diff_text
    assert "return 42" in diff_text


def test_test_runner_skips_host_find_spec_cov_on_container_backend(tmp_path: Path, monkeypatch):
    """P1.4: WorkspaceTestRunner must not use host find_spec('pytest_cov') when running in ContainerBackend/RunnerClient."""
    import importlib.util
    from app.schemas.workspace import WorkspaceTestExecutionRequest
    from sandbox.command_runner import WorkspaceCommandRunner
    from sandbox.test_runner import WorkspaceTestRunner

    ws = tmp_path / "task-cov"
    ws.mkdir()
    (ws / "test_sample.py").write_text("def test_ok(): assert True\n", encoding="utf-8")

    captured_cmds: list[list[str]] = []
    mock_backend = MagicMock()
    mock_backend.backend_type = "container"

    def fake_execute(**kwargs):
        captured_cmds.append([kwargs["command"], *kwargs.get("arguments", [])])
        return WorkspaceCommandResult(
            success=True,
            command=kwargs["command"],
            arguments=list(kwargs.get("arguments", [])),
            exit_code=0,
            stdout="1 passed",
            stderr="",
            duration_ms=5.0,
        )

    mock_backend.execute.side_effect = fake_execute
    cmd_runner = WorkspaceCommandRunner(backend=mock_backend)
    runner = WorkspaceTestRunner(command_runner=cmd_runner, backend=mock_backend)

    # Even if host has pytest_cov installed, remote container backend shouldn't assume host find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if name == "pytest_cov" else None)

    req = WorkspaceTestExecutionRequest(task_id="task-cov", framework="pytest", collect_coverage=True)
    runner.run_tests(ws, req)
    assert captured_cmds, "Expected container backend execute to be invoked"
    assert not any(arg.startswith("--cov") for arg in captured_cmds[0])


def test_cache_serialization_preserves_importance_score():
    """P1.4: cache_serialization preserves CodeChunk.importance_score across round-trip."""
    from uuid import uuid4
    from ai.retrieval.base import CodeChunk
    from ai.retrieval.cache_serialization import deserialize_chunks, serialize_chunks

    chunk = CodeChunk(
        id=uuid4(),
        repository_id=uuid4(),
        file_id=uuid4(),
        symbol_id=None,
        content="def foo(): pass",
        token_count=4,
        start_line=1,
        end_line=1,
        content_hash="abc",
        score=0.9,
        file_path="app/foo.py",
        importance_score=0.73,
    )
    serialized = serialize_chunks([chunk])
    restored = deserialize_chunks(serialized)
    assert restored is not None and len(restored) == 1
    assert restored[0].importance_score == pytest.approx(0.73)

