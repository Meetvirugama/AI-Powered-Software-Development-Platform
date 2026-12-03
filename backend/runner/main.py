"""Internal Runner Service Application.

Owner: AI Platform Security Architecture — Issue #200 / F20
Reference: Docs/security/sandbox/04-runner-service-design.md
"""

from __future__ import annotations

import hashlib
import logging
import os
import secrets
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, status

from app.core.config import settings
from app.core.secret_redaction import redact
from app.schemas.workspace import WorkspaceCommandResult
from app.services.git_branch import format_agent_branch_name
from runner.schemas import (
    RunnerCreateWorkspaceRequest,
    RunnerCreateWorkspaceResponse,
    RunnerDiffResponse,
    RunnerExecuteRequest,
    RunnerFileReadResponse,
    RunnerFileWriteRequest,
    RunnerFileWriteResponse,
    RunnerStatusResponse,
)
from sandbox.backend import SandboxBackend
from sandbox.command_runner import WorkspaceCommandRunner
from sandbox.container_backend import ContainerBackend, container_runtime_available
from sandbox.exceptions import (
    SandboxSecurityError,
    WorkspaceError,
    WorkspacePathEscapeError,
    WorkspacePolicyViolationError,
)
from sandbox.local_backend import LocalSubprocessBackend

logger = logging.getLogger(__name__)

_FORBIDDEN_BASE_REPO_PREFIXES = (
    "/etc",
    "/proc",
    "/sys",
    "/root",
    "/dev",
    "/boot",
    "/var/run",
    "/private/etc",
    "/private/var/run",
)

_ALLOWED_EXECUTION_POLICIES = frozenset({"offline_exec", "dependency_install"})


def resolve_server_network_policy(
    *,
    command: str,
    arguments: list[str],
    execution_policy: str,
    requested_network_enabled: bool = False,
) -> bool:
    """Enforce server-side network egress policy (never trust caller-controlled network_enabled).

    - 'offline_exec' (default): strictly disables networking (--network=none). Rejects
      any request attempting to enable networking via payload.network_enabled=True.
    - 'dependency_install': permits controlled egress ONLY for vetted Python pip install
      or Node npm ci/install commands with --ignore-scripts enforced.
    - Any unknown policy fails closed.
    """
    policy = (execution_policy or "").strip().lower()
    if policy not in _ALLOWED_EXECUTION_POLICIES:
        raise SandboxSecurityError(
            f"Unknown or disallowed execution_policy '{execution_policy}'. Allowed: {sorted(_ALLOWED_EXECUTION_POLICIES)}."
        )

    if policy == "offline_exec":
        if requested_network_enabled:
            raise SandboxSecurityError(
                "Caller-controlled network_enabled=True is forbidden under 'offline_exec' policy."
            )
        return False

    cmd_lower = (command or "").strip().lower()
    args = [str(a).strip() for a in (arguments or [])]
    if cmd_lower in ("python", "python3"):
        if len(args) >= 3 and args[0] == "-m" and args[1] == "pip" and args[2] == "install":
            return True
        raise SandboxSecurityError(
            "Policy 'dependency_install' only permits 'python -m pip install ...' for Python."
        )
    if cmd_lower == "npm":
        if len(args) >= 1 and args[0] in ("ci", "install"):
            if "--ignore-scripts" not in args:
                raise SandboxSecurityError(
                    "Policy 'dependency_install' requires '--ignore-scripts' for npm to block lifecycle script execution."
                )
            return True
        raise SandboxSecurityError(
            "Policy 'dependency_install' only permits 'npm ci --ignore-scripts' or 'npm install --ignore-scripts'."
        )
    raise SandboxSecurityError(
        f"Command '{command}' is not permitted under 'dependency_install' network policy."
    )


def _validate_base_repo_path(raw_path: str | None) -> Path | None:
    if not raw_path:
        return None
    raw_base = Path(raw_path)
    if ".." in raw_base.parts or raw_base.is_symlink():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Forbidden base_repo_path: traversal or symlink not allowed.",
        )
    resolved = raw_base.resolve()
    for prefix in _FORBIDDEN_BASE_REPO_PREFIXES:
        pref_path = Path(prefix)
        if resolved == pref_path or resolved.is_relative_to(pref_path):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Forbidden base_repo_path: system directory '{prefix}' is prohibited.",
            )
    return resolved


def get_runner_secret() -> str:
    """Retrieve the expected secret token for authenticating runner requests."""
    secret = getattr(settings, "runner_auth_secret", None) or os.environ.get("RUNNER_AUTH_SECRET", "")
    return secret.strip() if secret else ""


def verify_runner_auth(
    request: Request,
    x_runner_token: str | None = Header(default=None, alias="X-Runner-Token"),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> str:
    """Authenticate internal API calls using constant-time comparison."""
    expected = get_runner_secret()
    if not expected:
        # Fail closed by default even in development. Permit unauthenticated development
        # access only behind an explicit opt-in setting AND when binding/connecting to a loopback address.
        allow_unauth = (
            getattr(settings, "runner_allow_unauthenticated_dev", False)
            or os.environ.get("RUNNER_ALLOW_UNAUTHENTICATED_DEV", "").strip().lower() in ("true", "1")
        )
        client_host = request.client.host if (request and request.client) else None
        is_loopback = client_host in ("127.0.0.1", "::1", "localhost", "testclient")
        if (
            not getattr(settings, "is_production", False)
            and getattr(settings, "app_env", "") == "development"
            and allow_unauth
            and is_loopback
        ):
            return "dev-unauthenticated"
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Runner service is missing RUNNER_AUTH_SECRET configuration.",
        )

    provided = ""
    if x_runner_token:
        provided = x_runner_token.strip()
    elif authorization:
        parts = authorization.strip().split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            provided = parts[1].strip()

    if not provided or not secrets.compare_digest(provided, expected):
        logger.warning("runner_unauthorized_access_attempt")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing runner authentication token.",
        )
    return provided


def create_runner_app(backend: SandboxBackend | None = None) -> FastAPI:
    """Construct and configure the Runner Service FastAPI application."""
    runner_app = FastAPI(
        title="Agentic Software Development Platform — Secure Runner Service",
        version="1.0.0",
        docs_url=None if getattr(settings, "is_production", False) else "/docs",
        redoc_url=None,
    )

    # Initialize execution backend
    if backend is not None:
        exec_backend = backend
    else:
        # Default to ContainerBackend; fallback to LocalSubprocessBackend strictly in dev
        try:
            exec_backend = ContainerBackend()
        except Exception as exc:
            if not getattr(settings, "is_production", False):
                logger.warning(f"Container backend unavailable, using local dev backend: {exc}")
                exec_backend = LocalSubprocessBackend()
            else:
                raise
    command_validator = WorkspaceCommandRunner(backend=exec_backend)

    @runner_app.get("/health")
    def health_check(response: Response) -> dict[str, Any]:
        """Health check endpoint reporting runner readiness and gVisor status."""
        gvisor = getattr(exec_backend, "gvisor_available", False)
        is_prod = getattr(settings, "is_production", False)
        ready = not isinstance(exec_backend, ContainerBackend) or (
            container_runtime_available() and (gvisor if is_prod else True)
        )
        if not ready:
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        workspace_root = getattr(settings, "task_workspace_root", None)
        path = Path(workspace_root) if workspace_root else None
        shared_workspace_ready = bool(
            path and path.is_absolute() and path.is_dir() and os.access(path, os.R_OK | os.W_OK | os.X_OK)
        )
        return {
            "status": "healthy" if ready else "unhealthy",
            "service": "secure-runner-service",
            "backend": exec_backend.backend_type,
            "gvisor_verified": gvisor,
            "environment": getattr(settings, "app_env", "development"),
            "shared_workspace_ready": shared_workspace_ready,
        }

    @runner_app.post(
        "/internal/v1/workspaces",
        response_model=RunnerCreateWorkspaceResponse,
        dependencies=[Depends(verify_runner_auth)],
    )
    def create_workspace_endpoint(
        payload: RunnerCreateWorkspaceRequest,
    ) -> RunnerCreateWorkspaceResponse:
        try:
            base_path = _validate_base_repo_path(payload.base_repo_path)
            ws_path = exec_backend.create_workspace(payload.task_id, base_path)
            return RunnerCreateWorkspaceResponse(
                success=True,
                task_id=payload.task_id,
                workspace_path=str(ws_path),
                backend=exec_backend.backend_type,
            )
        except HTTPException:
            raise
        except (WorkspacePathEscapeError, SandboxSecurityError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=redact(str(exc)))
        except Exception as exc:
            logger.error(f"Workspace creation failed: {exc}")
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=redact(str(exc)))

    @runner_app.post(
        "/internal/v1/workspaces/{task_id}/exec",
        response_model=WorkspaceCommandResult,
        dependencies=[Depends(verify_runner_auth)],
    )
    def execute_command_endpoint(
        task_id: str,
        payload: RunnerExecuteRequest,
    ) -> WorkspaceCommandResult:
        try:
            command_validator.validate_command(payload.command, payload.arguments)
            cwd_path = Path(payload.cwd) if payload.cwd else None
            shared_root = getattr(settings, "task_workspace_root", None)
            if shared_root and cwd_path is not None and cwd_path.is_absolute():
                root = Path(shared_root).resolve()
                resolved = cwd_path.resolve()
                raw_slug = task_id[5:] if task_id.lower().startswith("task-") else task_id
                cleaned_short = format_agent_branch_name(raw_slug).replace("agent/task-", "")
                task_hash = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:8]
                expected_slug = f"task-{cleaned_short}-{task_hash}"
                valid_dir_name = resolved.name in (task_id, f"task-{task_id}", expected_slug)
                if (
                    resolved.parent != root
                    or not valid_dir_name
                    or not resolved.name.startswith("task-")
                    or not (resolved / ".git").exists()
                ):
                    raise SandboxSecurityError("Task commands require a checked-out workspace under TASK_WORKSPACE_ROOT.")
                cwd_path = resolved
            effective_network = resolve_server_network_policy(
                command=payload.command,
                arguments=payload.arguments,
                execution_policy=payload.execution_policy,
                requested_network_enabled=payload.network_enabled,
            )
            return exec_backend.execute(
                task_id=task_id,
                command=payload.command,
                arguments=payload.arguments,
                cwd=cwd_path,
                timeout_seconds=payload.timeout_seconds,
                custom_env=payload.custom_env,
                network_enabled=effective_network,
            )
        except (WorkspacePolicyViolationError, SandboxSecurityError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=redact(str(exc)))
        except Exception as exc:
            logger.error(f"Command execution failed: {exc}")
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=redact(str(exc)))

    @runner_app.get(
        "/internal/v1/workspaces/{task_id}/files",
        response_model=RunnerFileReadResponse,
        dependencies=[Depends(verify_runner_auth)],
    )
    def read_file_endpoint(
        task_id: str,
        path: str = Query(..., min_length=1, description="Workspace-relative file path"),
    ) -> RunnerFileReadResponse:
        try:
            content = exec_backend.read_file(task_id, path)
            return RunnerFileReadResponse(success=True, path=path, content=content)
        except WorkspacePathEscapeError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=redact(str(exc)))
        except WorkspaceError as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=redact(str(exc)))
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=redact(str(exc)))

    @runner_app.put(
        "/internal/v1/workspaces/{task_id}/files",
        response_model=RunnerFileWriteResponse,
        dependencies=[Depends(verify_runner_auth)],
    )
    def write_file_endpoint(
        task_id: str,
        payload: RunnerFileWriteRequest,
    ) -> RunnerFileWriteResponse:
        try:
            exec_backend.write_file(task_id, payload.path, payload.content)
            return RunnerFileWriteResponse(
                success=True,
                path=payload.path,
                bytes_written=len(payload.content.encode("utf-8")),
            )
        except WorkspacePathEscapeError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=redact(str(exc)))
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=redact(str(exc)))

    @runner_app.get(
        "/internal/v1/workspaces/{task_id}/diff",
        response_model=RunnerDiffResponse,
        dependencies=[Depends(verify_runner_auth)],
    )
    def get_diff_endpoint(task_id: str) -> RunnerDiffResponse:
        try:
            diff_text = exec_backend.get_diff(task_id)
            return RunnerDiffResponse(success=True, task_id=task_id, diff=diff_text)
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=redact(str(exc)))

    @runner_app.get(
        "/internal/v1/workspaces/{task_id}/status",
        response_model=RunnerStatusResponse,
        dependencies=[Depends(verify_runner_auth)],
    )
    def get_status_endpoint(task_id: str) -> RunnerStatusResponse:
        try:
            status_data = exec_backend.get_status(task_id)
            return RunnerStatusResponse(
                success=True,
                task_id=task_id,
                backend=exec_backend.backend_type,
                status=status_data.get("status", "UNKNOWN"),
                gvisor_verified=status_data.get("gvisor_verified", False),
                details=status_data,
            )
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=redact(str(exc)))

    @runner_app.delete(
        "/internal/v1/workspaces/{task_id}",
        dependencies=[Depends(verify_runner_auth)],
    )
    def destroy_workspace_endpoint(task_id: str) -> dict[str, Any]:
        try:
            exec_backend.destroy_workspace(task_id)
            return {"success": True, "task_id": task_id, "status": "DESTROYED"}
        except Exception as exc:
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=redact(str(exc)))

    return runner_app


app = create_runner_app()


def run_runner_server() -> None:
    """Start the Runner Service Uvicorn server when invoked via `python -m runner.main`."""
    import uvicorn

    host = (os.environ.get("RUNNER_HOST") or "0.0.0.0").strip()
    raw_port = os.environ.get("RUNNER_PORT") or os.environ.get("PORT") or "8080"
    try:
        port = int(raw_port)
    except ValueError:
        logger.warning("Invalid RUNNER_PORT/PORT '%s'; defaulting to 8080", raw_port)
        port = 8080

    try:
        graceful_timeout = int(os.environ.get("UVICORN_GRACEFUL_TIMEOUT") or "15")
    except ValueError:
        graceful_timeout = 15

    try:
        keep_alive = int(os.environ.get("UVICORN_KEEP_ALIVE") or "65")
    except ValueError:
        keep_alive = 65

    log_level = str(getattr(settings, "log_level", "INFO") or "INFO").strip().lower()

    logger.info(
        "runner_uvicorn_starting",
        extra={"host": host, "port": port, "log_level": log_level},
    )
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level=log_level,
        timeout_graceful_shutdown=graceful_timeout,
        timeout_keep_alive=keep_alive,
    )


if __name__ == "__main__":
    run_runner_server()
