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
WORKFLOW_PROCESSING_KEY = "task_workflow:processing"
WORKFLOW_DLQ_KEY = "task_workflow:dead_letter"
WORKFLOW_HEARTBEAT_KEY = "workflow_worker:heartbeat"
_DEFAULT_MAX_WORKFLOW_RETRIES = 3

__all__ = [
    "WORKFLOW_DLQ_KEY",
    "WORKFLOW_HEARTBEAT_KEY",
    "WORKFLOW_PROCESSING_KEY",
    "WORKFLOW_QUEUE_KEY",
    "enqueue_workflow_job",
    "generate_workflow_worker_id",
    "is_workflow_worker_alive",
    "main",
    "process_workflow_job",
    "recover_stale_workflow_jobs",
    "run_worker",
    "workflow_worker_loop",
]


def generate_workflow_worker_id() -> str:
    """Generate a unique identifier for a workflow worker instance."""
    hostname = socket.gethostname() or "unknown-host"
    return f"workflow-worker-{hostname}-{uuid.uuid4().hex[:8]}"


def _heartbeat_key_for_worker(worker_id: str) -> str:
    return f"{WORKFLOW_HEARTBEAT_KEY}:{worker_id}"


def is_workflow_worker_alive(redis_client: Any) -> bool:
    """Return True when at least one live workflow worker heartbeat key is present in Redis."""
    if redis_client is None:
        return False
    try:
        if hasattr(redis_client, "scan_iter"):
            for key in redis_client.scan_iter(match=f"{WORKFLOW_HEARTBEAT_KEY}:*"):
                if key:
                    return True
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
    for internal_key in ("_claimed_by", "_claimed_at", "attempts", "last_error", "dead_letter_reason"):
        data.pop(internal_key, None)
    input_data = AutonomousWorkflowInput.model_validate(data)
    return run_autonomous_task_workflow(input_data, workflow_id=workflow_id)


def _decode_raw_item(raw_item: Any) -> str:
    if isinstance(raw_item, bytes):
        return raw_item.decode("utf-8", errors="replace")
    return str(raw_item)


def recover_stale_workflow_jobs(
    redis_client: Any,
    *,
    max_retries: int = _DEFAULT_MAX_WORKFLOW_RETRIES,
    stale_seconds: float = 120.0,
) -> int:
    """Reclaim jobs stranded in WORKFLOW_PROCESSING_KEY whose worker heartbeat vanished or timed out."""
    if redis_client is None or not hasattr(redis_client, "lrange"):
        return 0
    recovered = 0
    try:
        items = list(redis_client.lrange(WORKFLOW_PROCESSING_KEY, 0, -1) or [])
    except Exception as exc:  # noqa: BLE001
        logger.debug("workflow_worker_recovery_scan_error: %s", exc)
        return 0

    now = time.time()
    for raw_item in items:
        raw_str = _decode_raw_item(raw_item)
        try:
            payload = json.loads(raw_str)
            if not isinstance(payload, dict):
                raise ValueError("Payload is not a JSON object")
        except Exception as parse_exc:  # noqa: BLE001
            dlq_entry = json.dumps(
                {"raw": raw_str, "dead_letter_reason": f"malformed_payload: {parse_exc}"},
                default=str,
            )
            redis_client.rpush(WORKFLOW_DLQ_KEY, dlq_entry)
            redis_client.lrem(WORKFLOW_PROCESSING_KEY, 1, raw_item)
            recovered += 1
            continue

        claimed_by = payload.get("_claimed_by")
        claimed_at = payload.get("_claimed_at")
        worker_alive = False
        if claimed_by and hasattr(redis_client, "get"):
            try:
                worker_alive = bool(redis_client.get(_heartbeat_key_for_worker(str(claimed_by))))
            except Exception:
                worker_alive = False
        is_fresh = isinstance(claimed_at, (int, float)) and (now - float(claimed_at)) <= stale_seconds
        if worker_alive and is_fresh:
            continue

        attempts = int(payload.get("attempts", 0) or 0)
        payload.pop("_claimed_by", None)
        payload.pop("_claimed_at", None)
        if attempts >= max_retries:
            payload["dead_letter_reason"] = "stale_processing_retries_exhausted"
            redis_client.rpush(WORKFLOW_DLQ_KEY, json.dumps(payload, default=str))
        else:
            payload["attempts"] = attempts + 1
            redis_client.rpush(WORKFLOW_QUEUE_KEY, json.dumps(payload, default=str))
        redis_client.lrem(WORKFLOW_PROCESSING_KEY, 1, raw_item)
        recovered += 1
    return recovered


async def _heartbeat_loop(
    redis_client: Any,
    worker_id: str,
    stop_event: asyncio.Event,
    interval: float = 10.0,
    ttl: int = 30,
    heartbeat_key: str | None = None,
) -> None:
    """Maintain per-worker heartbeat key in Redis while the worker is alive."""
    target_key = heartbeat_key or _heartbeat_key_for_worker(worker_id)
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
            await asyncio.to_thread(redis_client.set, target_key, payload, ex=ttl)
        except Exception as exc:  # noqa: BLE001
            logger.debug("workflow_worker_heartbeat_error: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass


def _pop_workflow_job(redis_client: Any, poll_timeout: int) -> tuple[Any, bool]:
    """Atomically move one job to WORKFLOW_PROCESSING_KEY when supported, else fallback to blpop."""
    if hasattr(redis_client, "blmove"):
        raw = redis_client.blmove(
            WORKFLOW_QUEUE_KEY,
            WORKFLOW_PROCESSING_KEY,
            poll_timeout,
            "RIGHT",
            "LEFT",
        )
        return raw, True
    if hasattr(redis_client, "brpoplpush"):
        raw = redis_client.brpoplpush(
            WORKFLOW_QUEUE_KEY,
            WORKFLOW_PROCESSING_KEY,
            timeout=poll_timeout,
        )
        return raw, True
    item = redis_client.blpop(WORKFLOW_QUEUE_KEY, timeout=poll_timeout)
    if not item:
        return None, False
    _, raw_job = item
    return raw_job, False


def _stamp_processing_claim(
    redis_client: Any,
    raw_job: Any,
    worker_id: str,
) -> Any:
    """Annotate an in-flight processing entry with worker ownership for stale lease detection."""
    try:
        parsed = json.loads(_decode_raw_item(raw_job))
        if not isinstance(parsed, dict):
            return raw_job
        parsed["_claimed_by"] = worker_id
        parsed["_claimed_at"] = time.time()
        stamped = json.dumps(parsed, default=str)
        if hasattr(redis_client, "lpush") and hasattr(redis_client, "lrem"):
            redis_client.lpush(WORKFLOW_PROCESSING_KEY, stamped)
            redis_client.lrem(WORKFLOW_PROCESSING_KEY, 1, raw_job)
            return stamped
    except Exception as exc:
        logger.debug("workflow_processing_claim_stamp_skipped: %s", exc)
    return raw_job


def _handle_failed_workflow_job(
    redis_client: Any,
    processing_item: Any,
    exc: Exception,
    *,
    in_processing: bool,
    max_retries: int = _DEFAULT_MAX_WORKFLOW_RETRIES,
) -> None:
    """Re-enqueue failed job with incremented attempts or route to dead-letter queue."""
    raw_str = _decode_raw_item(processing_item)
    try:
        payload = json.loads(raw_str)
        if not isinstance(payload, dict):
            payload = {"raw": raw_str}
    except Exception:
        payload = {"raw": raw_str}

    payload.pop("_claimed_by", None)
    payload.pop("_claimed_at", None)
    attempts = int(payload.get("attempts", 0) or 0)
    payload["last_error"] = str(exc)[:500]
    if attempts >= max_retries:
        payload["dead_letter_reason"] = "max_retries_exceeded"
        redis_client.rpush(WORKFLOW_DLQ_KEY, json.dumps(payload, default=str))
    else:
        payload["attempts"] = attempts + 1
        redis_client.rpush(WORKFLOW_QUEUE_KEY, json.dumps(payload, default=str))

    if in_processing and hasattr(redis_client, "lrem"):
        redis_client.lrem(WORKFLOW_PROCESSING_KEY, 1, processing_item)


async def workflow_worker_loop(stop_event: asyncio.Event, poll_timeout: int = 2) -> None:
    """Continuously pop and execute workflow jobs using reliable processing list + DLQ."""
    redis_sync = get_redis()
    worker_id = generate_workflow_worker_id()
    hb_key = _heartbeat_key_for_worker(worker_id)
    hb_task = asyncio.create_task(
        _heartbeat_loop(redis_sync, worker_id, stop_event, heartbeat_key=hb_key)
    )
    iterations = 0
    try:
        await asyncio.to_thread(recover_stale_workflow_jobs, redis_sync)
        while not stop_event.is_set():
            iterations += 1
            if iterations % 30 == 0:
                await asyncio.to_thread(recover_stale_workflow_jobs, redis_sync)
            try:
                raw_job, in_processing = await asyncio.to_thread(
                    _pop_workflow_job, redis_sync, poll_timeout
                )
                if not raw_job:
                    if poll_timeout == 0:
                        await asyncio.sleep(0.01)
                    continue
                processing_item = (
                    await asyncio.to_thread(_stamp_processing_claim, redis_sync, raw_job, worker_id)
                    if in_processing
                    else raw_job
                )
                try:
                    await asyncio.to_thread(process_workflow_job, raw_job)
                except Exception as job_exc:  # noqa: BLE001
                    logger.exception("workflow_worker_job_failed: %s", job_exc)
                    await asyncio.to_thread(
                        _handle_failed_workflow_job,
                        redis_sync,
                        processing_item,
                        job_exc,
                        in_processing=in_processing,
                    )
                else:
                    if in_processing and hasattr(redis_sync, "lrem"):
                        await asyncio.to_thread(
                            redis_sync.lrem, WORKFLOW_PROCESSING_KEY, 1, processing_item
                        )
            except RedisError as exc:
                logger.warning("workflow_worker_redis_error: %s", exc)
                await asyncio.sleep(1.0)
            except Exception as exc:  # noqa: BLE001
                logger.exception("workflow_worker_loop_error: %s", exc)
    finally:
        stop_event.set()
        hb_task.cancel()
        await asyncio.gather(hb_task, return_exceptions=True)
        try:
            await asyncio.to_thread(redis_sync.delete, hb_key)
        except Exception as exc:
            logger.debug("workflow_heartbeat_cleanup_skipped: %s", exc)


def _build_worker_llm_gateway(redis_client: Any = None) -> Any:
    """Initialize LLMGateway for standalone workflow worker processes."""
    from app.core.lifespan import build_llm_gateway

    return build_llm_gateway(redis_client=redis_client)


async def run_worker() -> None:
    """Run workflow worker with initialized LLM orchestrator, SSE broker, and graceful shutdown."""
    from app.core.lifespan import _LoopBoundGateway
    from app.services.sse_redis_streams import configure_sse_broker
    from app.services.task_execution_orchestrator import (
        TaskExecutionOrchestrator,
        set_default_task_execution_orchestrator,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _request_stop() -> None:
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_stop)
        except NotImplementedError:
            pass

    redis_async = await get_redis_async()
    configure_sse_broker(redis_client=redis_async, loop=loop)

    raw_gateway = None
    bound_gateway = None
    try:
        raw_gateway = _build_worker_llm_gateway(redis_async)
        bound_gateway = _LoopBoundGateway(raw_gateway, loop=loop) if raw_gateway is not None else None
        orchestrator = TaskExecutionOrchestrator(llm_gateway=bound_gateway)
        set_default_task_execution_orchestrator(orchestrator)
        await workflow_worker_loop(stop_event)
    finally:
        set_default_task_execution_orchestrator(None)
        configure_sse_broker(redis_client=None, loop=None)
        if bound_gateway is not None and hasattr(bound_gateway, "aclose"):
            try:
                await bound_gateway.aclose()
            except Exception as exc:  # noqa: BLE001
                logger.debug("workflow_worker_gateway_close_error: %s", exc)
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
