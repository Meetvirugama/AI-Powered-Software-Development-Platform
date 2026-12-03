"""Combined worker ASGI entrypoint running both sync and investigation loops (Option A / §18.4)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI, Response, status

from app.core.config import get_settings, validate_runtime_credentials
from app.core.logging import configure_logging
from app.workers.investigation_worker import generate_worker_id as gen_inv_worker_id, run_worker as run_inv_worker
from app.workers.sync_worker import generate_worker_id as gen_sync_worker_id, run_worker as run_sync_worker

logger = logging.getLogger(__name__)


@asynccontextmanager
async def _combined_lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level)
    if settings.is_production:
        validate_runtime_credentials(settings)
    stop_event = asyncio.Event()
    app.state.sync_worker = asyncio.create_task(
        run_sync_worker(gen_sync_worker_id(), stop_event=stop_event)
    )
    app.state.investigation_worker = asyncio.create_task(
        run_inv_worker(gen_inv_worker_id(), stop_event=stop_event)
    )
    try:
        yield
    finally:
        stop_event.set()
        for task in (app.state.sync_worker, app.state.investigation_worker):
            try:
                await task
            except Exception:
                logger.exception("background_app_worker_error")


worker_app = FastAPI(lifespan=_combined_lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@worker_app.get("/health")
async def background_health(response: Response) -> dict[str, str]:
    sync_ok = not worker_app.state.sync_worker.done()
    inv_ok = not worker_app.state.investigation_worker.done()
    ready = sync_ok and inv_ok
    if not ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {
        "status": "ready" if ready else "degraded",
        "sync_worker": "running" if sync_ok else "stopped",
        "investigation_worker": "running" if inv_ok else "stopped",
    }
