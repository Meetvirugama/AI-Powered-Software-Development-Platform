"""Two-Phase Dependency Installation and Offline Test Execution Pipeline.

Owner: AI Platform Security Architecture — Issue #200 / F20
Reference: Docs/security/sandbox/06-dependency-installation.md

Security & Reliability Guarantees:
- Phase A (dependency_install): Uses deterministic commands (`npm ci --ignore-scripts`
  when `package-lock.json` exists, `pip install --no-cache-dir --disable-pip-version-check`)
  inside the isolated sandbox container (never on the host).
- Fail-closed: If Phase A fails, Phase B is NOT executed on an incomplete environment.
- Phase B (offline_exec): Executes tests strictly with `network_enabled=False` (`--network=none`).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from app.schemas.workspace import WorkspaceCommandResult

from sandbox.backend import SandboxBackend

logger = logging.getLogger(__name__)


class TwoPhaseExecutionService:
    """Orchestrates Phase A (controlled dependency installation) and Phase B (offline execution)."""

    PYTHON_MANIFESTS: tuple[str, ...] = (
        "requirements.txt",
        "requirements-dev.txt",
        "pyproject.toml",
        "setup.py",
        "Pipfile",
    )

    NODE_MANIFESTS: tuple[str, ...] = (
        "package.json",
        "package-lock.json",
    )

    @classmethod
    def detect_manifests(cls, workspace_path: Path) -> dict[str, Any]:
        """Detect presence of package manifests within the workspace directory."""
        if not workspace_path.exists() or not workspace_path.is_dir():
            return {
                "has_python": False,
                "python_manifests": [],
                "has_node": False,
                "node_manifests": [],
                "has_package_lock": False,
            }

        found_py: list[str] = [
            m for m in cls.PYTHON_MANIFESTS if (workspace_path / m).is_file()
        ]
        found_node: list[str] = [
            m for m in cls.NODE_MANIFESTS if (workspace_path / m).is_file()
        ]

        return {
            "has_python": len(found_py) > 0,
            "python_manifests": found_py,
            "has_node": len(found_node) > 0,
            "node_manifests": found_node,
            "has_package_lock": (workspace_path / "package-lock.json").is_file(),
        }

    @classmethod
    def install_dependencies(
        cls,
        task_id: str,
        backend: SandboxBackend,
        workspace_path: Path,
        timeout_seconds: int = 120,
    ) -> list[WorkspaceCommandResult]:
        """Phase A: Install dependencies inside the sandbox with controlled network policy.

        Executes strictly within the sandbox container (never on the API/VM host).
        """
        manifests = cls.detect_manifests(workspace_path)
        results: list[WorkspaceCommandResult] = []

        # Target directory for installed dependencies inside the task workspace:
        # In container/runner backends, the workspace is mounted at /workspace.
        # Installing to /workspace/.deps ensures packages persist across ephemeral containers
        # and are discoverable via PYTHONPATH in Phase B.
        deps_dir = (
            "/workspace/.deps"
            if getattr(backend, "backend_type", "") in ("container", "runner")
            else str((workspace_path / ".deps").resolve())
        )

        # 1. Python dependencies (deterministic pip install with no cache)
        if manifests["has_python"]:
            if (workspace_path / "requirements.txt").is_file():
                logger.info(
                    "Phase A: Installing Python requirements.txt for task '%s' into %s",
                    task_id,
                    deps_dir,
                )
                res = backend.execute(
                    task_id=task_id,
                    command="python",
                    arguments=[
                        "-m",
                        "pip",
                        "install",
                        "--target",
                        deps_dir,
                        "--no-cache-dir",
                        "--disable-pip-version-check",
                        "-r",
                        "requirements.txt",
                    ],
                    timeout_seconds=timeout_seconds,
                    network_enabled=True,
                )
                res.sandbox_status = "PHASE_A_DEPENDENCY_INSTALL"
                results.append(res)
                if not res.success:
                    return results
            if (workspace_path / "requirements-dev.txt").is_file():
                logger.info(
                    "Phase A: Installing Python requirements-dev.txt for task '%s' into %s",
                    task_id,
                    deps_dir,
                )
                res = backend.execute(
                    task_id=task_id,
                    command="python",
                    arguments=[
                        "-m",
                        "pip",
                        "install",
                        "--target",
                        deps_dir,
                        "--no-cache-dir",
                        "--disable-pip-version-check",
                        "-r",
                        "requirements-dev.txt",
                    ],
                    timeout_seconds=timeout_seconds,
                    network_enabled=True,
                )
                res.sandbox_status = "PHASE_A_DEPENDENCY_INSTALL"
                results.append(res)
                if not res.success:
                    return results
            elif not (workspace_path / "requirements.txt").is_file() and (
                workspace_path / "pyproject.toml"
            ).is_file():
                logger.info(
                    "Phase A: Installing pyproject.toml dependencies for task '%s' into %s",
                    task_id,
                    deps_dir,
                )
                res = backend.execute(
                    task_id=task_id,
                    command="python",
                    arguments=[
                        "-m",
                        "pip",
                        "install",
                        "--target",
                        deps_dir,
                        "--no-cache-dir",
                        "--disable-pip-version-check",
                        ".",
                    ],
                    timeout_seconds=timeout_seconds,
                    network_enabled=True,
                )
                res.sandbox_status = "PHASE_A_DEPENDENCY_INSTALL"
                results.append(res)
                if not res.success:
                    return results

        # 2. Node.js dependencies (prefer `npm ci --ignore-scripts` when package-lock.json exists)
        if manifests["has_node"]:
            if manifests["has_package_lock"]:
                npm_args = ["ci", "--ignore-scripts", "--no-audit", "--no-fund"]
                logger.info(
                    "Phase A: Installing Node dependencies via `npm ci --ignore-scripts` for task '%s'",
                    task_id,
                )
            else:
                npm_args = [
                    "install",
                    "--ignore-scripts",
                    "--prefer-offline",
                    "--no-audit",
                    "--no-fund",
                ]
                logger.info(
                    "Phase A: Installing Node dependencies via `npm install --ignore-scripts` for task '%s'",
                    task_id,
                )
            res = backend.execute(
                task_id=task_id,
                command="npm",
                arguments=npm_args,
                timeout_seconds=timeout_seconds,
                network_enabled=True,
            )
            res.sandbox_status = "PHASE_A_DEPENDENCY_INSTALL"
            results.append(res)

        return results

    @classmethod
    def execute_offline_tests(
        cls,
        task_id: str,
        backend: SandboxBackend,
        command: str = "pytest",
        arguments: Sequence[str] | None = None,
        timeout_seconds: int = 60,
    ) -> WorkspaceCommandResult:
        """Phase B: Execute test suite strictly without network egress (--network=none)."""
        logger.info(
            "Phase B: Executing offline tests for task '%s' with command '%s'",
            task_id,
            command,
        )
        res = backend.execute(
            task_id=task_id,
            command=command,
            arguments=arguments,
            timeout_seconds=timeout_seconds,
            network_enabled=False,  # Enforces --network=none in container
        )
        res.sandbox_status = "PHASE_B_OFFLINE_EXECUTION"
        return res

    @classmethod
    def run_two_phase_pipeline(
        cls,
        task_id: str,
        backend: SandboxBackend,
        workspace_path: Path,
        test_command: str = "pytest",
        test_arguments: Sequence[str] | None = None,
        install_deps: bool = True,
        install_timeout: int = 120,
        test_timeout: int = 60,
    ) -> dict[str, Any]:
        """Coordinate full two-phase workflow: Phase A install -> Phase B offline test.

        Fails closed: if Phase A dependency installation fails, Phase B is aborted so
        tests never run against an incomplete or broken dependency environment.
        """
        install_results: list[WorkspaceCommandResult] = []
        if install_deps:
            install_results = cls.install_dependencies(
                task_id=task_id,
                backend=backend,
                workspace_path=workspace_path,
                timeout_seconds=install_timeout,
            )

        install_failed = any(not r.success for r in install_results)
        if install_failed:
            logger.error(
                "Phase A dependency installation failed for task '%s'; aborting Phase B offline execution.",
                task_id,
            )
            first_err = next((r.error or r.stderr for r in install_results if not r.success), "Dependency installation failed")
            return {
                "task_id": task_id,
                "phase_a_install_results": [r.model_dump() for r in install_results],
                "phase_a_success": False,
                "phase_b_test_result": None,
                "overall_success": False,
                "error": f"Phase A dependency installation failed: {first_err}",
            }

        # Phase B: Offline execution
        test_result = cls.execute_offline_tests(
            task_id=task_id,
            backend=backend,
            command=test_command,
            arguments=test_arguments,
            timeout_seconds=test_timeout,
        )

        return {
            "task_id": task_id,
            "phase_a_install_results": [r.model_dump() for r in install_results],
            "phase_a_success": True,
            "phase_b_test_result": test_result.model_dump(),
            "overall_success": test_result.success,
        }
