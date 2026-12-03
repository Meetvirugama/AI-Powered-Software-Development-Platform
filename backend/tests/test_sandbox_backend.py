"""Unit Tests for SandboxBackend, Factory, and Fail-Closed Security Policies.

Owner: AI Platform Security Architecture — Issue #200 / F20
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.core.config import Settings
from sandbox.backend import SandboxBackend
from sandbox.container_backend import ContainerBackend
from sandbox.exceptions import (
    RunnerAuthenticationError,
    RunnerUnavailableError,
    SandboxConfigurationError,
    SandboxSecurityError,
)
from sandbox.factory import SandboxFactory
from sandbox.local_backend import LocalSubprocessBackend
from sandbox.runner_client import RunnerClient


def test_sandbox_factory_local_in_dev(monkeypatch):
    """Verify that LocalSubprocessBackend is provisioned when in development."""
    monkeypatch.setattr("sandbox.factory.settings.app_env", "development")

    backend = SandboxFactory.get_backend("local")
    assert isinstance(backend, LocalSubprocessBackend)
    assert backend.backend_type == "local"


def test_sandbox_factory_rejects_local_in_production(monkeypatch):
    """Verify that requesting LocalSubprocessBackend in production hard-fails closed."""
    monkeypatch.setattr("sandbox.factory.settings.app_env", "production")

    with pytest.raises(SandboxSecurityError) as exc_info:
        SandboxFactory.get_backend("local")

    assert "LocalSubprocessBackend is strictly forbidden in production" in str(exc_info.value)


def test_sandbox_factory_rejects_unknown_backend(monkeypatch):
    """Verify that unrecognized backend names fail closed."""
    monkeypatch.setattr("sandbox.factory.settings.app_env", "development")

    with pytest.raises(SandboxConfigurationError) as exc_info:
        SandboxFactory.get_backend("unsupported_backend_xyz")

    assert "Unsupported or invalid sandbox backend type" in str(exc_info.value)


def test_local_backend_direct_instantiation_fails_in_production(monkeypatch):
    """Verify LocalSubprocessBackend constructor directly refuses production."""
    monkeypatch.setattr("sandbox.local_backend.settings.app_env", "production")

    with pytest.raises(SandboxSecurityError) as exc_info:
        LocalSubprocessBackend()

    assert "LocalSubprocessBackend is strictly forbidden in production" in str(exc_info.value)


def test_local_backend_workspace_operations(tmp_path, monkeypatch):
    """Verify basic workspace read, write, and execute in local development."""
    monkeypatch.setattr("sandbox.local_backend.settings.app_env", "development")

    backend = LocalSubprocessBackend(base_workspaces_dir=tmp_path)
    ws_path = backend.create_workspace("task-dev-1")
    assert ws_path.exists()

    # Write and read a file
    backend.write_file("task-dev-1", "hello.txt", "Hello Sandbox")
    assert backend.read_file("task-dev-1", "hello.txt") == "Hello Sandbox"

    # Status & usage
    status = backend.get_status("task-dev-1")
    assert status["status"] == "READY"
    assert status["backend"] == "local"

    # Cleanup
    backend.destroy_workspace("task-dev-1")
    assert not ws_path.exists()


def test_runner_client_mutual_auth_and_unavailable(monkeypatch):
    """Verify RunnerClient sets bearer token headers and fails closed on network outage."""
    client = RunnerClient(
        base_url="http://runner.internal:8080",
        auth_secret="super-secret-token-12345",
    )
    assert client.backend_type == "runner"
    assert client._client.headers.get("X-Runner-Token") == "super-secret-token-12345"
    assert client._client.headers.get("Authorization") == "Bearer super-secret-token-12345"

    # Mock connection failure: must raise RunnerUnavailableError, NEVER fallback to host subprocess
    with patch.object(client._client, "post", side_effect=httpx.ConnectError("Connection refused")):
        with pytest.raises(RunnerUnavailableError) as exc_info:
            client.create_workspace("task-999")
        assert "is unreachable" in str(exc_info.value)
        assert "no uncontained fallback is permitted" in str(exc_info.value)


def test_container_backend_builds_hardened_docker_command(tmp_path, monkeypatch):
    """Verify ContainerBackend constructs Docker CLI call with all required security flags."""
    monkeypatch.setattr("sandbox.container_backend.settings.sandbox_cpu_limit", 2.0)
    monkeypatch.setattr("sandbox.container_backend.settings.sandbox_memory_limit", "4g")
    monkeypatch.setattr("sandbox.container_backend.settings.sandbox_pid_limit", 512)
    monkeypatch.setattr("sandbox.container_backend.settings.sandbox_use_gvisor", False)

    backend = ContainerBackend(base_workspaces_dir=tmp_path, use_gvisor=False)
    backend.create_workspace("task-docker-1")

    captured_cmds = []

    def mock_popen(cmd, **kwargs):
        captured_cmds.append(cmd)
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = MagicMock()
        mock_proc.stdout.read.side_effect = [b"test passed\n", b""]
        mock_proc.stderr = MagicMock()
        mock_proc.stderr.read.side_effect = [b""]
        mock_proc.wait.return_value = 0
        return mock_proc

    with patch("sandbox.container_backend.subprocess.Popen", side_effect=mock_popen):
        res = backend.execute(
            task_id="task-docker-1",
            command="pytest",
            arguments=["-v"],
            network_enabled=False,
        )
        assert res.success is True
        assert "test passed" in res.stdout

    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]

    # Verify all strict isolation flags
    assert "--network=none" in cmd
    assert "--read-only" in cmd
    assert "--cap-drop=ALL" in cmd
    assert "--security-opt=no-new-privileges" in cmd
    assert "--cpus=2.0" in cmd
    assert "--memory=4g" in cmd
    assert "--pids-limit=512" in cmd
    assert any("/tmp:rw,noexec,nosuid" in c for c in cmd)
    assert any(":/workspace:rw" in c for c in cmd)


def test_container_backend_network_enabled_environment(tmp_path, monkeypatch):
    """Verify that network_enabled=True omits offline guards, does not leak host PATH/HOME, and sets local caches."""
    monkeypatch.setattr("sandbox.container_backend.settings.sandbox_use_gvisor", False)
    # Set host environment variables that must NOT leak into the container
    monkeypatch.setenv("PATH", "/usr/host/bin:/opt/host/bin")
    monkeypatch.setenv("HOME", "/Users/hostuser")
    monkeypatch.setenv("TEMP", "/tmp/host_temp")

    backend = ContainerBackend(base_workspaces_dir=tmp_path, use_gvisor=False)
    backend.create_workspace("task-phase-a")

    captured_cmds = []

    def mock_popen(cmd, **kwargs):
        captured_cmds.append(cmd)
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = MagicMock()
        mock_proc.stdout.read.side_effect = [b"installed successfully\n", b""]
        mock_proc.stderr = MagicMock()
        mock_proc.stderr.read.side_effect = [b""]
        mock_proc.wait.return_value = 0
        return mock_proc

    with patch("sandbox.container_backend.subprocess.Popen", side_effect=mock_popen):
        res = backend.execute(
            task_id="task-phase-a",
            command="python",
            arguments=["-m", "pip", "install", "-r", "requirements.txt"],
            network_enabled=True,
        )
        assert res.success is True

    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]

    # 1. Network must be enabled (no --network=none)
    assert "--network=none" not in cmd

    # 2. Extract -e env arguments passed to docker run
    env_args = {}
    for i, part in enumerate(cmd):
        if part == "-e" and i + 1 < len(cmd):
            kv = cmd[i + 1]
            k, v = kv.split("=", 1)
            env_args[k] = v

    # 3. Offline guards must NOT be present when network_enabled=True
    assert "PIP_NO_INDEX" not in env_args
    assert "NPM_CONFIG_OFFLINE" not in env_args

    # 4. Host environment variables must NOT leak into container
    assert env_args.get("PATH") != "/usr/host/bin:/opt/host/bin"
    assert "PATH" not in env_args  # Uses Docker container's own internal PATH
    assert env_args.get("HOME") == "/tmp"  # Container-local writable HOME
    assert env_args.get("TMPDIR") == "/tmp"
    assert env_args.get("PIP_CACHE_DIR") == "/tmp/.cache/pip"
    assert "/workspace/.deps" in env_args.get("PYTHONPATH", "")


def test_destroy_workspace_containment_safety(tmp_path):
    """Verify destroy_workspace rejects '.' and never deletes base_workspaces_dir."""
    # 1. ContainerBackend safety check
    c_backend = ContainerBackend(base_workspaces_dir=tmp_path, use_gvisor=False)
    ws_1 = c_backend.create_workspace("task-c-1")
    assert ws_1.exists()

    # Attempting to destroy '.' or '' must NOT delete base directory
    c_backend.destroy_workspace(".")
    assert tmp_path.exists()
    assert ws_1.exists()

    c_backend.destroy_workspace("")
    assert tmp_path.exists()
    assert ws_1.exists()

    # Destroying valid task deletes only that task
    c_backend.destroy_workspace("task-c-1")
    assert tmp_path.exists()
    assert not ws_1.exists()

    # 2. LocalSubprocessBackend safety check
    from sandbox.local_backend import LocalSubprocessBackend
    l_backend = LocalSubprocessBackend(base_workspaces_dir=tmp_path)
    ws_2 = l_backend.create_workspace("task-l-1")
    assert ws_2.exists()

    l_backend.destroy_workspace(".")
    assert tmp_path.exists()
    assert ws_2.exists()

    l_backend.destroy_workspace("")
    assert tmp_path.exists()
    assert ws_2.exists()

    l_backend.destroy_workspace("task-l-1")
    assert tmp_path.exists()
    assert not ws_2.exists()


def test_container_backend_fails_closed_when_gvisor_missing_in_production(tmp_path, monkeypatch):
    """P0.2: Production ContainerBackend with use_gvisor=True must fail closed if runsc is unavailable."""
    from sandbox.exceptions import SandboxSecurityError

    monkeypatch.setattr("sandbox.container_backend.settings.app_env", "production", raising=False)
    monkeypatch.setattr("sandbox.container_backend.shutil.which", lambda _name: None)
    with patch("sandbox.container_backend.subprocess.run", return_value=MagicMock(returncode=0, stdout="{}")):
        with pytest.raises(SandboxSecurityError):
            backend = ContainerBackend(base_workspaces_dir=tmp_path, use_gvisor=True)
            backend.create_workspace("task-prod-no-runsc")
            backend.execute(task_id="task-prod-no-runsc", command="pytest", arguments=["-q"])


def test_container_backend_strict_env_allowlist_drops_unlisted_vars(tmp_path, monkeypatch):
    """P0.2: ContainerBackend must apply strict custom_env allowlist matching WorkspaceCommandRunner."""
    monkeypatch.setattr("sandbox.container_backend.settings.sandbox_use_gvisor", False, raising=False)
    backend = ContainerBackend(base_workspaces_dir=tmp_path, use_gvisor=False)
    backend.create_workspace("task-env-allow")

    captured_cmds = []

    def mock_popen(cmd, **kwargs):
        captured_cmds.append(cmd)
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = MagicMock()
        mock_proc.stdout.read.side_effect = [b"ok\n", b""]
        mock_proc.stderr = MagicMock()
        mock_proc.stderr.read.side_effect = [b""]
        mock_proc.wait.return_value = 0
        return mock_proc

    with patch("sandbox.container_backend.subprocess.Popen", side_effect=mock_popen):
        backend.execute(
            task_id="task-env-allow",
            command="pytest",
            arguments=["-q"],
            custom_env={
                "MY_SECRET_TOKEN": "mock-top-secret-fixture",
                "RANDOM_UNLISTED_VAR": "should-not-leak",
                "NODE_ENV": "test",
                "LANG": "C.UTF-8",
            },
        )

    cmd = captured_cmds[0]
    env_args = {
        cmd[i + 1].split("=", 1)[0]: cmd[i + 1].split("=", 1)[1]
        for i in range(len(cmd) - 1)
        if cmd[i] == "-e" and "=" in cmd[i + 1]
    }
    assert env_args.get("NODE_ENV") == "test"
    assert env_args.get("LANG") == "C.UTF-8"
    assert "MY_SECRET_TOKEN" not in env_args
    assert "RANDOM_UNLISTED_VAR" not in env_args


def test_container_backend_skips_ro_mount_for_git_worktree_pointer_file(tmp_path, monkeypatch):
    """P0.2: Worktree .git pointer files must not be mounted :ro over /workspace/.git."""
    monkeypatch.setattr("sandbox.container_backend.settings.sandbox_use_gvisor", False, raising=False)
    backend = ContainerBackend(base_workspaces_dir=tmp_path, use_gvisor=False)
    ws = backend.create_workspace("task-worktree")
    (ws / ".git").write_text("gitdir: /repo/.git/worktrees/task-worktree\n", encoding="utf-8")

    captured_cmds = []

    def mock_popen(cmd, **kwargs):
        captured_cmds.append(cmd)
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = MagicMock()
        mock_proc.stdout.read.side_effect = [b"ok\n", b""]
        mock_proc.stderr = MagicMock()
        mock_proc.stderr.read.side_effect = [b""]
        mock_proc.wait.return_value = 0
        return mock_proc

    with patch("sandbox.container_backend.subprocess.Popen", side_effect=mock_popen):
        backend.execute(task_id="task-worktree", command="pytest", arguments=["-q"])

    assert not any(":/workspace/.git:ro" in part for part in captured_cmds[0])


def test_execute_raw_command_rejects_non_git_commands(tmp_path):
    """P0.2: execute_raw_command must block arbitrary non-git binaries."""
    from sandbox.command_runner import WorkspaceCommandRunner
    from sandbox.exceptions import WorkspacePolicyViolationError

    runner = WorkspaceCommandRunner()
    with pytest.raises(WorkspacePolicyViolationError):
        runner.execute_raw_command(["sh", "-c", "echo pwned"], cwd=tmp_path)


def test_execute_raw_command_rejects_disallowed_git_subcommands_and_flags(tmp_path):
    """execute_raw_command must fail closed on unsafe git subcommands and execution flags."""
    from sandbox.command_runner import WorkspaceCommandRunner
    from sandbox.exceptions import WorkspacePolicyViolationError

    runner = WorkspaceCommandRunner()
    with pytest.raises(WorkspacePolicyViolationError):
        runner.execute_raw_command(["git", "push", "origin", "main"], cwd=tmp_path)
    with pytest.raises(WorkspacePolicyViolationError):
        runner.execute_raw_command(["git", "-c", "core.fsmonitor=evil", "status"], cwd=tmp_path)
    with pytest.raises(WorkspacePolicyViolationError):
        runner.execute_raw_command(["git", "fetch", "--upload-pack=evil", "origin"], cwd=tmp_path)
