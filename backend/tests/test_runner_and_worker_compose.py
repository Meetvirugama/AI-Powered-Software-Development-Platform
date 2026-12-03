"""Tests for Runner Uvicorn entrypoint, docker-compose.worker.yml, and .env.worker.example."""

from __future__ import annotations

import inspect
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_runner_main_has_uvicorn_entrypoint_and_respects_env(monkeypatch):
    """Verify `python -m runner.main` invokes Uvicorn with configured host/port/timeouts."""
    import runner.main as runner_main

    source = inspect.getsource(runner_main)
    assert 'if __name__ == "__main__":' in source
    assert "run_runner_server()" in source

    fake_uvicorn = MagicMock()
    monkeypatch.setitem(__import__("sys").modules, "uvicorn", fake_uvicorn)
    monkeypatch.setenv("RUNNER_HOST", "127.0.0.1")
    monkeypatch.setenv("RUNNER_PORT", "8085")
    monkeypatch.setenv("UVICORN_GRACEFUL_TIMEOUT", "20")
    monkeypatch.setenv("UVICORN_KEEP_ALIVE", "70")

    runner_main.run_runner_server()

    fake_uvicorn.run.assert_called_once()
    args, kwargs = fake_uvicorn.run.call_args
    assert args[0] is runner_main.app
    assert kwargs["host"] == "127.0.0.1"
    assert kwargs["port"] == 8085
    assert kwargs["timeout_graceful_shutdown"] == 20
    assert kwargs["timeout_keep_alive"] == 70


def test_runner_main_defaults_to_0_0_0_0_and_8080(monkeypatch):
    """Verify default runner bind host and port when env vars are unset."""
    import runner.main as runner_main

    fake_uvicorn = MagicMock()
    monkeypatch.setitem(__import__("sys").modules, "uvicorn", fake_uvicorn)
    monkeypatch.delenv("RUNNER_HOST", raising=False)
    monkeypatch.delenv("RUNNER_PORT", raising=False)
    monkeypatch.delenv("PORT", raising=False)

    runner_main.run_runner_server()

    _, kwargs = fake_uvicorn.run.call_args
    assert kwargs["host"] == "0.0.0.0"
    assert kwargs["port"] == 8080


def test_docker_compose_worker_yml_structure_and_isolation():
    """Verify docker-compose.worker.yml is worker-only, loopback-bound, and VM-tuned."""
    compose_path = REPO_ROOT / "docker-compose.worker.yml"
    if not compose_path.is_file():
        pytest.skip("docker-compose.worker.yml not yet added to repository root")

    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = data.get("services", {})
    assert set(services.keys()) == {"runner", "workflow_worker", "sync_worker", "webhook_worker"}
    for forbidden in ("api", "postgres", "redis"):
        assert forbidden not in services

    runner_svc = services["runner"]
    assert runner_svc["ports"] == ["127.0.0.1:8080:8080"]
    assert runner_svc["environment"]["SERVICE_ROLE"] == "runner"
    assert runner_svc["environment"]["SANDBOX_USE_GVISOR"] == "true"
    assert runner_svc["environment"]["SANDBOX_RUNTIME"] == "runsc"
    assert runner_svc["stop_grace_period"] == "45s"
    assert ".env.worker" in runner_svc["env_file"]
    assert runner_svc["logging"]["driver"] == "json-file"

    wf_svc = services["workflow_worker"]
    assert wf_svc["environment"]["SERVICE_ROLE"] == "workflow_worker"
    assert wf_svc["environment"]["RUNNER_BASE_URL"] == "http://runner:8080"
    assert wf_svc["depends_on"]["runner"]["condition"] == "service_healthy"
    assert not any("docker.sock" in str(v) for v in wf_svc.get("volumes", []))

    assert services["sync_worker"]["environment"]["SERVICE_ROLE"] == "sync_worker"
    assert services["webhook_worker"]["environment"]["SERVICE_ROLE"] == "webhook_worker"


def test_env_worker_example_contains_required_vm_settings_and_no_secrets():
    """Verify .env.worker.example exists, has VM-safe defaults, and contains no real secrets."""
    env_path = REPO_ROOT / ".env.worker.example"
    assert env_path.is_file(), ".env.worker.example must exist at repo root"

    content = env_path.read_text(encoding="utf-8")
    kv: dict[str, str] = {}
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        kv[k.strip()] = v.strip()

    assert kv["APP_ENV"] == "production"
    assert kv["SANDBOX_BACKEND"] == "runner"
    assert kv["SANDBOX_USE_GVISOR"] == "true"
    assert kv["SANDBOX_RUNTIME"] == "runsc"
    assert kv["SANDBOX_CPU_LIMIT"] == "1.0"
    assert kv["SANDBOX_MEMORY_LIMIT"] == "1536m"
    assert kv["SANDBOX_PID_LIMIT"] == "128"
    assert kv["SANDBOX_MAX_CONCURRENT_TASKS"] == "2"
    assert kv["WORKFLOW_WORKER_MAX_CONCURRENT_JOBS"] == "1"
    assert kv["RUNNER_AUTH_SECRET"] == ""
    assert kv["JWT_SECRET"] == ""
    assert kv["GROQ_API_KEY"] == ""
    assert kv["JINA_API_KEY"] == ""
