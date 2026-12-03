"""Health and readiness check endpoints used by local tooling, Docker, Kubernetes, and CI."""

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from app.core.http_client import get_shared_http_client
from fastapi import APIRouter, Request, Response, status
from sqlalchemy import func, select, text

from app.core.config import Settings, get_settings
from app.core.database import SessionLocal
from app.core.redis import get_redis
from app.models.sync_job import SyncJob, SyncJobStatus
from app.models.webhook_event import GitHubWebhookEvent, WebhookEventStatus
from app.schemas.health import (
    ComponentHealth,
    LiveHealthResponse,
    OperationalReadinessMetrics,
    ReadinessResponse,
    WorkerHeartbeatSummary,
)
from sandbox.container_backend import container_runtime_available, gvisor_runtime_registered

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])

_SCANNER_PROBE_CACHE_TTL_SECONDS = 60.0
_SCANNER_PROBE_CACHE: dict[tuple[str, str | None, str], tuple[float, bool]] = {}
_ORIG_SUBPROCESS_RUN = subprocess.run
_ORIG_SHUTIL_WHICH = shutil.which


def _probe_scanner_runtime(tool: str) -> bool:
    """Verify a scanner binary/module actually executes cleanly (bounded & cached in prod)."""
    cmd_path = shutil.which(tool)
    if tool in ("ruff", "bandit"):
        cmd = [cmd_path, "--version"] if cmd_path else [sys.executable, "-m", tool, "--version"]
    elif cmd_path:
        cmd = [cmd_path, "--version"]
    else:
        return False

    cache_key = (tool, cmd_path, sys.executable)
    use_cache = subprocess.run is _ORIG_SUBPROCESS_RUN and shutil.which is _ORIG_SHUTIL_WHICH
    now = time.monotonic()
    if use_cache:
        cached = _SCANNER_PROBE_CACHE.get(cache_key)
        if cached is not None and (now - cached[0]) < _SCANNER_PROBE_CACHE_TTL_SECONDS:
            return cached[1]

    available = False
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        available = proc.returncode == 0
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        logger.debug("scanner_runtime_probe_failed", extra={"tool": tool, "error": str(exc)})
        available = False

    if use_cache:
        _SCANNER_PROBE_CACHE[cache_key] = (now, available)
    return available


def _collect_scanner_availability() -> dict[str, bool]:
    return {
        "ruff": _probe_scanner_runtime("ruff"),
        "bandit": _probe_scanner_runtime("bandit"),
        "semgrep": _probe_scanner_runtime("semgrep"),
        "gitleaks": _probe_scanner_runtime("gitleaks"),
    }


def _collect_worker_heartbeat_keys(redis_client: Any) -> list[Any]:
    """Prefer non-blocking Redis SCAN (scan_iter) with safe keys() fallback for test doubles."""
    import logging

    health_log = logging.getLogger(__name__)
    scan_iter_fn = getattr(redis_client, "scan_iter", None)
    if callable(scan_iter_fn):
        try:
            raw_scan = scan_iter_fn(match="worker:heartbeat:*", count=100)
            if not type(raw_scan).__module__.startswith("unittest.mock") and hasattr(
                raw_scan, "__iter__"
            ):
                return list(raw_scan)
        except Exception as exc:
            health_log.warning("health_redis_scan_iter_fallback", extra={"error": str(exc)})
    keys_fn = getattr(redis_client, "keys", None)
    if callable(keys_fn):
        try:
            raw_keys = keys_fn("worker:heartbeat:*")
            if isinstance(raw_keys, (list, tuple, set)):
                return list(raw_keys)
        except Exception as exc:
            health_log.warning("health_redis_keys_fallback_failed", extra={"error": str(exc)})
    return []


async def _sandbox_backend_ready(settings: Settings) -> bool:
    backend = settings.sandbox_backend.strip().lower()
    if backend == "runner":
        if (
            not settings.task_workspace_root
            or not settings.runner_base_url
            or not settings.runner_auth_secret
        ):
            return False
        root = Path(settings.task_workspace_root)
        if (
            not root.is_absolute()
            or not root.is_dir()
            or not os.access(root, os.R_OK | os.W_OK | os.X_OK)
        ):
            return False
        try:
            result = await get_shared_http_client().get(
                f"{settings.runner_base_url.rstrip('/')}/health", timeout=2.0,
            )
            result.raise_for_status()
            data = result.json()
            return (
                isinstance(data, dict)
                and data.get("status") == "healthy"
                and data.get("backend") == "container"
                and data.get("shared_workspace_ready") is True
                and (not settings.is_production or data.get("gvisor_verified") is True)
            )
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            logger.debug("readiness_check_runner_failed")
            return False
    if backend == "container":
        docker_ok = await asyncio.to_thread(container_runtime_available)
        if not docker_ok:
            return False
        if settings.is_production:
            return await asyncio.to_thread(gvisor_runtime_registered)
        return True
    return backend == "local" and not settings.is_production


def _count_webhook_backlog() -> int:
    with SessionLocal() as db:
        raw = db.scalar(
            select(func.count())
            .select_from(GitHubWebhookEvent)
            .where(
                GitHubWebhookEvent.status.in_(
                    (WebhookEventStatus.PENDING, WebhookEventStatus.RETRY)
                )
            )
        )
        return int(raw) if isinstance(raw, int) and not isinstance(raw, bool) else 0


def _oldest_running_sync_job_age_s() -> float | None:
    with SessionLocal() as db:
        oldest = db.scalar(
            select(func.min(func.coalesce(SyncJob.started_at, SyncJob.created_at))).where(
                SyncJob.status == SyncJobStatus.RUNNING
            )
        )
        if not isinstance(oldest, datetime):
            return None
        if oldest.tzinfo is None:
            oldest = oldest.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - oldest).total_seconds())


@router.get(
    "/health",
    response_model=LiveHealthResponse,
    summary="Check API liveness (legacy/default)",
)
@router.get(
    "/health/live",
    response_model=LiveHealthResponse,
    summary="Check API liveness",
)
async def health_liveness() -> LiveHealthResponse:
    """Return basic process liveness without requiring external dependencies."""
    current_settings = get_settings()
    return LiveHealthResponse(
        status="ok",
        version=current_settings.app_version,
        commit_sha=current_settings.app_commit_sha,
    )


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    summary="Check complete system readiness",
    responses={
        200: {"description": "All core systems ready or operating in degraded mode"},
        503: {"description": "Primary dependencies (database) unhealthy"},
    },
)
async def health_readiness(request: Request, response: Response) -> ReadinessResponse:
    """Deep readiness check validating database, Redis, and configured service availability."""
    settings = get_settings()

    # 1. Database check (non-blocking thread with resilient timeout for cloud pools)
    db_health = ComponentHealth(status="unhealthy")

    def _sync_db_check() -> None:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))

    try:
        await asyncio.wait_for(asyncio.to_thread(_sync_db_check), timeout=5.0)
        db_health = ComponentHealth(status="healthy", message="Connected to PostgreSQL")
    except asyncio.TimeoutError:
        logger.warning("readiness_check_db_timeout")
        db_health = ComponentHealth(status="unhealthy", message="Database connection timed out")
    except Exception as exc:
        logger.warning("readiness_check_db_failed", extra={"error": str(exc)})
        db_health = ComponentHealth(status="unhealthy", message="Database connection failed")

    # 2. Redis check (non-blocking thread with resilient timeout)
    redis_health = ComponentHealth(status="unhealthy")

    def _sync_redis_check() -> bool:
        redis_client = get_redis()
        return bool(redis_client.ping())

    try:
        ping_ok = await asyncio.wait_for(asyncio.to_thread(_sync_redis_check), timeout=5.0)
        if ping_ok:
            redis_health = ComponentHealth(status="healthy", message="Connected to Redis")
        else:
            redis_health = ComponentHealth(status="degraded", message="Redis ping returned False")
    except asyncio.TimeoutError:
        logger.warning("readiness_check_redis_timeout")
        redis_health = ComponentHealth(status="degraded", message="Redis ping timed out")
    except Exception as exc:
        logger.warning("readiness_check_redis_failed", extra={"error": str(exc)})
        redis_health = ComponentHealth(
            status="degraded", message="Redis unavailable (caching/rate-limiting degraded)"
        )

    # 3. AI / LLM Gateway check
    readiness_map = getattr(request.app.state, "service_readiness", {})
    llm_gateway = getattr(request.app.state, "llm_gateway", None)
    if llm_gateway is not None:
        llm_health = ComponentHealth(status="healthy", message="LLM Gateway initialized")
    else:
        llm_health = ComponentHealth(status="degraded", message="No AI provider configured")

    rag_pipeline = getattr(request.app.state, "rag_pipeline", None)
    if rag_pipeline is None:
        rag_health = ComponentHealth(status="unhealthy", message="RAG pipeline not initialized")
    elif not hasattr(rag_pipeline, "retriever"):
        rag_health = ComponentHealth(status="healthy", message="RAG pipeline initialized")
    else:
        retriever = getattr(rag_pipeline, "retriever", None)
        missing_vector_retriever = False
        if retriever is not None:
            try:
                from ai.retrieval.hybrid import HybridRetriever

                if (
                    isinstance(retriever, HybridRetriever)
                    and getattr(retriever, "vector_retriever", None) is None
                ):
                    missing_vector_retriever = True
            except ImportError:
                pass
        has_retriever = retriever is not None and not missing_vector_retriever
        has_llm = getattr(rag_pipeline, "llm", None) is not None or llm_gateway is not None
        if has_retriever and has_llm:
            rag_health = ComponentHealth(
                status="healthy", message="RAG pipeline ready (retriever and LLM configured)"
            )
        elif not has_retriever and not has_llm:
            rag_health = ComponentHealth(
                status="unhealthy",
                message="RAG pipeline unavailable (retriever and LLM gateway missing)",
            )
        elif not has_retriever:
            degraded_msg = (
                "RAG pipeline degraded (vector retriever unavailable: missing Jina API key)"
                if missing_vector_retriever
                else "RAG pipeline degraded (retriever unavailable: missing Jina API key)"
            )
            rag_health = ComponentHealth(
                status="degraded",
                message=degraded_msg,
            )
        else:
            rag_health = ComponentHealth(
                status="degraded",
                message="RAG pipeline degraded (LLM gateway unavailable)",
            )

    # 4. Service mapping summary
    services_summary = {k: ("healthy" if v else "unavailable") for k, v in readiness_map.items()}

    # 5. Operational metrics (OPT-24 & SYNC-002)
    sync_worker_heartbeat_age_s: float | None = None
    webhook_backlog: int | None = None
    oldest_running_job_age_s: float | None = None
    active_workers: list[WorkerHeartbeatSummary] = []
    worker_versions: list[str] = []
    queue_depth: int | None = None
    processing_depth: int | None = None
    dead_letter_depth: int | None = None

    if db_health.status == "healthy":
        try:
            webhook_backlog = await asyncio.wait_for(
                asyncio.to_thread(_count_webhook_backlog), timeout=2.0
            )
        except Exception:
            logger.debug("readiness_check_webhook_backlog_failed")
        try:
            oldest_running_job_age_s = await asyncio.wait_for(
                asyncio.to_thread(_oldest_running_sync_job_age_s),
                timeout=2.0,
            )
        except Exception:
            logger.debug("readiness_check_oldest_running_job_failed")

    if redis_health.status == "healthy":
        def _collect_redis_ops_metrics() -> tuple[
            list[WorkerHeartbeatSummary],
            list[str],
            float | None,
            int | None,
            int | None,
            int | None,
        ]:
            r = get_redis()
            now_ts = time.time()
            keys = _collect_worker_heartbeat_keys(r)
            collected_workers: list[WorkerHeartbeatSummary] = []
            collected_versions: list[str] = []
            for k in keys:
                raw_val = r.get(k)
                if not isinstance(raw_val, (str, bytes)) or not raw_val:
                    continue
                try:
                    hb_data = json.loads(raw_val)
                    if not isinstance(hb_data, dict):
                        continue
                    hb_time = float(hb_data.get("last_heartbeat", 0))
                    if hb_time <= 0:
                        continue
                    hb_age = max(0.0, now_ts - hb_time)
                    commit_sha = hb_data.get("commit_sha")
                    if (
                        isinstance(commit_sha, str)
                        and commit_sha
                        and commit_sha not in collected_versions
                    ):
                        collected_versions.append(commit_sha)
                    raw_job_started = hb_data.get("job_started_at")
                    job_started_at: float | None = None
                    job_age_s: float | None = None
                    if isinstance(raw_job_started, (int, float)) and not isinstance(
                        raw_job_started, bool
                    ):
                        job_started_at = float(raw_job_started)
                        job_age_s = max(0.0, now_ts - job_started_at)
                    collected_workers.append(
                        WorkerHeartbeatSummary(
                            worker_id=str(hb_data.get("worker_id") or k),
                            commit_sha=commit_sha if isinstance(commit_sha, str) else None,
                            state=str(hb_data.get("state") or "unknown"),
                            heartbeat_age_s=hb_age,
                            current_job_id=(
                                str(hb_data["current_job_id"])
                                if hb_data.get("current_job_id") is not None
                                else None
                            ),
                            stage=str(hb_data["stage"])
                            if hb_data.get("stage") is not None
                            else None,
                            job_started_at=job_started_at,
                            job_age_s=job_age_s,
                        )
                    )
                except Exception as exc:
                    logger.debug("Failed parsing worker heartbeat JSON: %s", exc)

            min_hb_age = (
                min(w.heartbeat_age_s for w in collected_workers) if collected_workers else None
            )
            q_depth: int | None = None
            p_depth: int | None = None
            d_depth: int | None = None
            if hasattr(r, "llen"):
                raw_q = r.llen("sync_jobs")
                if isinstance(raw_q, int) and not isinstance(raw_q, bool):
                    q_depth = raw_q
                raw_p = r.llen("sync_jobs:processing")
                if isinstance(raw_p, int) and not isinstance(raw_p, bool):
                    p_depth = raw_p
                raw_d = r.llen("sync_jobs:dead_letter")
                if isinstance(raw_d, int) and not isinstance(raw_d, bool):
                    d_depth = raw_d
            return collected_workers, collected_versions, min_hb_age, q_depth, p_depth, d_depth

        try:
            (
                active_workers,
                worker_versions,
                sync_worker_heartbeat_age_s,
                queue_depth,
                processing_depth,
                dead_letter_depth,
            ) = await asyncio.wait_for(asyncio.to_thread(_collect_redis_ops_metrics), timeout=3.0)
        except Exception as exc:
            logger.debug("operational_metrics_redis_error", extra={"error": str(exc)})

    lease_ttl = float(getattr(settings, "sync_worker_lease_ttl_seconds", 60))
    job_timeout = float(getattr(settings, "sync_job_timeout_seconds", 600))
    worker_liveness_ok = any(w.heartbeat_age_s <= lease_ttl for w in active_workers)
    worker_progress_ok = True
    if oldest_running_job_age_s is not None and oldest_running_job_age_s > job_timeout:
        worker_progress_ok = False
    if not worker_liveness_ok and ((queue_depth or 0) > 0 or (processing_depth or 0) > 0):
        worker_progress_ok = False

    workflow_worker_alive: bool | None = None
    workflow_queue_depth: int | None = None
    workflow_processing_depth: int | None = None
    workflow_retry_depth: int | None = None
    workflow_dead_letter_depth: int | None = None
    if redis_health.status == "healthy":
        def _collect_workflow_ops_metrics() -> tuple[bool, dict[str, int]]:
            from app.workers.workflow_worker import (
                get_workflow_queue_metrics,
                is_workflow_worker_alive,
            )

            r_wf = get_redis()
            return is_workflow_worker_alive(r_wf), get_workflow_queue_metrics(r_wf)

        try:
            workflow_worker_alive, wf_metrics = await asyncio.wait_for(
                asyncio.to_thread(_collect_workflow_ops_metrics),
                timeout=3.0,
            )
            workflow_queue_depth = wf_metrics["queue_depth"]
            workflow_processing_depth = wf_metrics["processing_depth"]
            workflow_retry_depth = wf_metrics["retry_depth"]
            workflow_dead_letter_depth = wf_metrics["dead_letter_depth"]
        except Exception as wf_exc:
            logger.debug("workflow_metrics_readiness_error: %s", wf_exc)

    scanner_availability, sandbox_backend_ok = await asyncio.gather(
        asyncio.to_thread(_collect_scanner_availability), _sandbox_backend_ready(settings),
    )
    gvisor_verified: bool | None = None
    if settings.sandbox_backend.strip().lower() == "container":
        gvisor_verified = await asyncio.to_thread(gvisor_runtime_registered)

    operations = OperationalReadinessMetrics(
        app_commit_sha=getattr(settings, "app_commit_sha", None),
        sync_worker_heartbeat_age_s=sync_worker_heartbeat_age_s,
        worker_liveness_ok=worker_liveness_ok,
        worker_progress_ok=worker_progress_ok,
        worker_versions=worker_versions,
        active_workers=active_workers,
        queue_depth=queue_depth,
        processing_depth=processing_depth,
        dead_letter_depth=dead_letter_depth,
        oldest_running_job_age_s=oldest_running_job_age_s,
        webhook_backlog=webhook_backlog,
        scanner_availability=scanner_availability,
        sandbox_backend_ok=sandbox_backend_ok,
        gvisor_verified=gvisor_verified,
        workflow_worker_alive=workflow_worker_alive,
        workflow_queue_depth=workflow_queue_depth,
        workflow_processing_depth=workflow_processing_depth,
        workflow_retry_depth=workflow_retry_depth,
        workflow_dead_letter_depth=workflow_dead_letter_depth,
    )

    # Determine overall status
    if db_health.status == "unhealthy":
        overall_status = "not_ready"
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    elif (
        not sandbox_backend_ok
        or redis_health.status == "degraded"
        or llm_health.status == "degraded"
        or rag_health.status in ("degraded", "unhealthy")
    ):
        overall_status = "degraded"
    else:
        overall_status = "ready"

    return ReadinessResponse(
        status=overall_status,
        version=settings.app_version,
        database=db_health,
        redis=redis_health,
        llm_gateway=llm_health,
        rag_pipeline=rag_health,
        services=services_summary,
        operations=operations if _may_view_operations(request, settings) else None,
    )


def _may_view_operations(request: Request, settings: Settings) -> bool:
    """Operational telemetry (worker hostnames, job ids, commit SHAs, queue depths, scanner
    availability) is shown to everyone outside production, but only to admins in production.

    /health/ready is a public path, so JWTMiddleware sets ``request.state.role`` only when the
    caller sends a valid token. Probes and smoke tests keep ``status``, ``database`` and ``redis``.
    """
    if not settings.is_production:
        return True
    role = getattr(getattr(request, "state", None), "role", None)
    return isinstance(role, str) and role.strip().lower() == "admin"
