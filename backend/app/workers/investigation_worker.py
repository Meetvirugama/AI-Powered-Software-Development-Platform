"""Standalone worker process for durable Postgres-backed bug investigations (§18.4)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
import os
import signal
import socket
import sys
import uuid

from fastapi import FastAPI, Response, status

from app.core.config import get_settings, validate_runtime_credentials
from app.core.database import SessionLocal
from app.core.http_client import close_shared_http_client
from app.core.logging import configure_logging
from app.core.redis import close_redis, close_redis_async, get_redis
from app.services.investigation.orchestrator import ClaimedJob, InvestigationOrchestrator
from app.services.investigation.queue import claim_next, heartbeat

logger = logging.getLogger(__name__)


def generate_worker_id() -> str:
    hostname = socket.gethostname() or "unknown-host"
    return f"inv-worker-{hostname}-{uuid.uuid4().hex[:8]}"


def _wait_wake_redis(timeout_s: int = 20) -> bool:
    try:
        cli = get_redis()
        if cli is not None:
            cli.blpop(["inv:wake"], timeout=timeout_s)
            return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("investigation_wake_redis_failed", extra={"error": str(exc)})
    return False


async def _heartbeat_task(
    inv_id: uuid.UUID,
    worker_id: str,
    lease_s: int,
    interval_s: float,
    stop_evt: asyncio.Event,
) -> None:
    while not stop_evt.is_set():
        await asyncio.sleep(interval_s)
        if stop_evt.is_set():
            break
        try:
            def _beat() -> bool:
                with SessionLocal() as session:
                    return heartbeat(session, inv_id, worker_id, lease_s)

            ok = await asyncio.to_thread(_beat)
            if not ok:
                logger.warning("investigation_heartbeat_lost", extra={"investigation_id": str(inv_id)})
                break
        except Exception as exc:  # noqa: BLE001
            logger.debug("investigation_heartbeat_error", extra={"error": str(exc)})


async def run_worker(
    worker_id: str | None = None,
    *,
    stop_event: asyncio.Event | None = None,
) -> None:
    settings = get_settings()
    active_id = worker_id or generate_worker_id()
    stop_evt = stop_event or asyncio.Event()
    concurrency = max(1, int(getattr(settings, "investigation_worker_concurrency", 1)))
    lease_s = int(getattr(settings, "investigation_lease_seconds", 120))
    hb_s = float(getattr(settings, "investigation_heartbeat_seconds", 30))
    poll_min = float(getattr(settings, "investigation_poll_min_s", 2.0))
    poll_max = float(getattr(settings, "investigation_poll_max_s", 30.0))
    wake_redis = bool(getattr(settings, "investigation_wake_via_redis", True))

    sem = asyncio.Semaphore(concurrency)
    orchestrator = InvestigationOrchestrator(session_factory=SessionLocal)
    idle_sleep = poll_min

    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop_evt.set)
            except (NotImplementedError, RuntimeError):
                pass

    logger.info("investigation_worker_started", extra={"worker_id": active_id, "concurrency": concurrency})

    async def _run_job(inv_id: uuid.UUID) -> None:
        async with sem:
            job_stop = asyncio.Event()
            hb = asyncio.create_task(_heartbeat_task(inv_id, active_id, lease_s, hb_s, job_stop))
            try:
                await orchestrator.run(
                    ClaimedJob(investigation_id=inv_id, worker_id=active_id, lease_seconds=lease_s)
                )
            finally:
                job_stop.set()
                hb.cancel()
                try:
                    await hb
                except asyncio.CancelledError:
                    pass

    active_tasks: set[asyncio.Task[None]] = set()
    while not stop_evt.is_set():
        def _claim() -> uuid.UUID | None:
            with SessionLocal() as session:
                inv = claim_next(session, active_id, lease_s)
                return inv.id if inv is not None else None

        claimed_id = None
        if len(active_tasks) < concurrency:
            try:
                claimed_id = await asyncio.to_thread(_claim)
            except Exception as exc:  # noqa: BLE001
                logger.warning("investigation_claim_failed", extra={"error": str(exc)})

        if claimed_id is not None:
            idle_sleep = poll_min
            t = asyncio.create_task(_run_job(claimed_id))
            active_tasks.add(t)
            t.add_done_callback(active_tasks.discard)
            continue

        if wake_redis:
            woke = await asyncio.to_thread(_wait_wake_redis, int(min(20, poll_max)))
            if woke:
                idle_sleep = poll_min
                continue

        try:
            await asyncio.wait_for(stop_evt.wait(), timeout=idle_sleep)
        except asyncio.TimeoutError:
            idle_sleep = min(poll_max, idle_sleep * 2)

    if active_tasks:
        await asyncio.gather(*active_tasks, return_exceptions=True)

    try:
        await close_shared_http_client()
        close_redis()
        await close_redis_async()
    except Exception as exc:  # noqa: BLE001
        logger.debug("investigation_worker_cleanup_error", extra={"error": str(exc)})
    logger.info("investigation_worker_stopped", extra={"worker_id": active_id})


@asynccontextmanager
async def _worker_lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)
    if settings.is_production:
        validate_runtime_credentials(settings)
    stop_event = asyncio.Event()
    app.state.worker_id = generate_worker_id()
    app.state.worker = asyncio.create_task(run_worker(app.state.worker_id, stop_event=stop_event))
    try:
        yield
    finally:
        stop_event.set()
        try:
            await app.state.worker
        except Exception:
            logger.exception("investigation_worker_failed")


worker_app = FastAPI(lifespan=_worker_lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@worker_app.get("/health")
async def worker_health(response: Response) -> dict[str, str]:
    healthy = bool(getattr(worker_app.state, "worker", None) and not worker_app.state.worker.done())
    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {"status": "ready" if healthy else "not_ready", "worker": os.getenv("SERVICE_ROLE", "investigation_worker")}


def main() -> None:
    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        pass
    except Exception:
        logger.exception("investigation_worker_fatal_error")
        sys.exit(1)


if __name__ == "__main__":
    main()
