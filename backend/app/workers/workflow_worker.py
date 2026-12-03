"""Durable Redis-backed background worker for autonomous task workflows."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
import sys
import time
import uuid
from typing import Any

from redis.exceptions import RedisError

from app.core.logging import configure_logging
from app.core.redis import close_redis, close_redis_async, get_redis, get_redis_async

logger = logging.getLogger(__name__)

WORKFLOW_QUEUE_KEY = "task_workflow:queue"
WORKFLOW_HEARTBEAT_KEY = "workflow_worker:heartbeat"

__all__ = [
    "WORKFLOW_HEARTBEAT_KEY",
    "WORKFLOW_QUEUE_KEY",
    "enqueue_workflow_job",
    "generate_workflow_worker_id",
    "is_workflow_worker_alive",
    "main",
    "process_workflow_job",
    "run_worker",
    "workflow_worker_loop",
]


def generate_workflow_worker_id() -> str:
    """Generate a unique identifier for a workflow worker instance."""
    hostname = socket.gethostname() or "unknown-host"
    return f"workflow-worker-{hostname}-{uuid.uuid4().hex[:8]}"


def is_workflow_worker_alive(redis_client: Any) -> bool:
    """Return True when a live workflow worker heartbeat key is present in Redis."""
    if redis_client is None:
        return False
    try:
        return bool(redis_client.get(WORKFLOW_HEARTBEAT_KEY))
    except Exception:
        return False


def enqueue_workflow_job(redis_client: Any, payload: dict[str, Any]) -> int:
    """Serialize and push an autonomous workflow job onto the Redis queue."""
    if redis_client is None:
        raise RuntimeError("Redis client is required to enqueue workflow jobs.")
    serialized = json.dumps(payload, default=str)
    return int(redis_client.rpush(WORKFLOW_QUEUE_KEY, serialized) or 0)


def process_workflow_job(raw_payload: str | bytes | dict[str, Any]) -> Any:
    """Parse a workflow queue payload and execute run_autonomous_task_workflow."""
    from ai.workflows.autonomous_task_workflow import (
        AutonomousWorkflowInput,
        run_autonomous_task_workflow,
    )

    if isinstance(raw_payload, bytes):
        raw_payload = raw_payload.decode("utf-8", errors="replace")
    data = json.loads(raw_payload) if isinstance(raw_payload, str) else dict(raw_payload)

    workflow_id = data.pop("workflow_id", None)
    input_data = AutonomousWorkflowInput.model_validate(data)
    return run_autonomous_task_workflow(input_data, workflow_id=workflow_id)


async def _heartbeat_loop(
    redis_client: Any,
    worker_id: str,
    stop_event: asyncio.Event,
    interval: float = 10.0,
    ttl: int = 30,
) -> None:
    """Maintain WORKFLOW_HEARTBEAT_KEY in Redis while the worker is alive."""
    while not stop_event.is_set():
        try:
            payload = json.dumps(
                {
                    "worker_id": worker_id,
                    "pid": os.getpid(),
                    "hostname": socket.gethostname(),
                    "last_heartbeat": time.time(),
                }
            )
            await asyncio.to_thread(redis_client.set, WORKFLOW_HEARTBEAT_KEY, payload, ex=ttl)
        except Exception as exc:  # noqa: BLE001
            logger.debug("workflow_worker_heartbeat_error: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass


async def workflow_worker_loop(stop_event: asyncio.Event, poll_timeout: int = 2) -> None:
    """Continuously pop and execute workflow jobs from WORKFLOW_QUEUE_KEY."""
    redis_sync = get_redis()
    worker_id = generate_workflow_worker_id()
    hb_task = asyncio.create_task(_heartbeat_loop(redis_sync, worker_id, stop_event))
    try:
        while not stop_event.is_set():
            try:
                item = await asyncio.to_thread(redis_sync.blpop, WORKFLOW_QUEUE_KEY, timeout=poll_timeout)
                if not item:
                    continue
                _, raw_job = item
                await asyncio.to_thread(process_workflow_job, raw_job)
            except RedisError as exc:
                logger.warning("workflow_worker_redis_error: %s", exc)
                await asyncio.sleep(1.0)
            except Exception as exc:  # noqa: BLE001
                logger.exception("workflow_worker_job_failed: %s", exc)
    finally:
        stop_event.set()
        hb_task.cancel()
        await asyncio.gather(hb_task, return_exceptions=True)
        try:
            await asyncio.to_thread(redis_sync.delete, WORKFLOW_HEARTBEAT_KEY)
        except Exception:
            pass


async def run_worker() -> None:
    """Run workflow worker with SIGINT/SIGTERM graceful shutdown handling."""
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _request_stop() -> None:
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop)
        except NotImplementedError:
            pass

    await get_redis_async()
    try:
        await workflow_worker_loop(stop_event)
    finally:
        await close_redis_async()
        close_redis()


def main() -> int:
    configure_logging()
    try:
        asyncio.run(run_worker())
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:  # noqa: BLE001
        logger.critical("workflow_worker_crashed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
