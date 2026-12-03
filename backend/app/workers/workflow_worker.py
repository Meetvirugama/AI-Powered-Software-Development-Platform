"""Durable Redis-backed background worker for autonomous task workflows.

Reliability Guarantees:
- Atomic job claiming (`LMOVE` / `RPOPLPUSH`) from `task_workflow:queue` into
  `task_workflow:processing` — jobs are never lost if a worker crashes mid-flight.
- Per-job TTL lease (`task_workflow:lease:<workflow_id>`) renewed by a heartbeat
  loop while execution is in progress.
- Per-task mutual exclusion lock (`task_workflow:lock:<task_id>`) preventing
  two workers from executing the same task simultaneously.
- Idempotency deduplication (`task_workflow:idempotency:<key>`) on enqueue.
- Automatic stale-job recovery for crashed workers + delayed exponential-backoff
  retries (`task_workflow:retry`) + bounded dead-letter queue (`task_workflow:dead_letter`).
- Bounded job concurrency (default 1 for 2-vCPU VM) and graceful SIGTERM/SIGINT drain.
"""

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
from datetime import UTC, datetime
from typing import Any

from redis.exceptions import RedisError

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.redis import close_redis, close_redis_async, get_redis, get_redis_async
from app.core.secret_redaction import redact

logger = logging.getLogger(__name__)

WORKFLOW_QUEUE_KEY = "task_workflow:queue"
WORKFLOW_PROCESSING_KEY = "task_workflow:processing"
WORKFLOW_RETRY_KEY = "task_workflow:retry"
WORKFLOW_DLQ_KEY = "task_workflow:dead_letter"
WORKFLOW_LEASE_KEY_PREFIX = "task_workflow:lease:"
WORKFLOW_TASK_LOCK_PREFIX = "task_workflow:lock:"
WORKFLOW_IDEMPOTENCY_PREFIX = "task_workflow:idempotency:"
WORKFLOW_HEARTBEAT_KEY = "workflow_worker:heartbeat"
WORKFLOW_WORKER_HEARTBEAT_PREFIX = "workflow_worker:heartbeat:"

_IDEMPOTENCY_TTL_SECONDS = 86_400
_DLQ_MAX_ENTRIES = 500

_RELEASE_LOCK_LUA = (
    "if redis.call('GET', KEYS[1]) == ARGV[1] then "
    "return redis.call('DEL', KEYS[1]) "
    "else return 0 end"
)

__all__ = [
    "WORKFLOW_DLQ_KEY",
    "WORKFLOW_HEARTBEAT_KEY",
    "WORKFLOW_IDEMPOTENCY_PREFIX",
    "WORKFLOW_LEASE_KEY_PREFIX",
    "WORKFLOW_PROCESSING_KEY",
    "WORKFLOW_QUEUE_KEY",
    "WORKFLOW_RETRY_KEY",
    "WORKFLOW_TASK_LOCK_PREFIX",
    "WORKFLOW_WORKER_HEARTBEAT_PREFIX",
    "ack_workflow_job",
    "acquire_job_lease",
    "acquire_task_lock",
    "claim_workflow_job",
    "enqueue_workflow_job",
    "generate_workflow_worker_id",
    "get_workflow_queue_metrics",
    "is_workflow_worker_alive",
    "main",
    "process_workflow_job",
    "promote_due_retry_jobs",
    "recover_stale_workflow_jobs",
    "release_job_lease",
    "release_task_lock",
    "renew_job_lease",
    "renew_task_lock",
    "run_worker",
    "workflow_worker_loop",
]


def _decode_raw(val: Any) -> str:
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="replace")
    return str(val)


def _safe_parse_job(raw_payload: str | bytes | dict[str, Any]) -> dict[str, Any]:
    if isinstance(raw_payload, dict):
        return dict(raw_payload)
    text = _decode_raw(raw_payload)
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("Workflow job payload must be a JSON object.")
    return parsed


def generate_workflow_worker_id() -> str:
    """Generate a unique identifier for a workflow worker instance."""
    hostname = socket.gethostname() or "unknown-host"
    return f"workflow-worker-{hostname}-{uuid.uuid4().hex[:8]}"


def _heartbeat_key_for_worker(worker_id: str) -> str:
    return f"{WORKFLOW_WORKER_HEARTBEAT_PREFIX}{worker_id}"


def is_workflow_worker_alive(redis_client: Any) -> bool:
    """Return True when at least one live workflow worker heartbeat key is present in Redis."""
    if redis_client is None:
        return False
    try:
        scan_iter = getattr(redis_client, "scan_iter", None)
        if callable(scan_iter):
            try:
                keys = scan_iter(match=f"{WORKFLOW_WORKER_HEARTBEAT_PREFIX}*", count=20)
            except TypeError:
                keys = scan_iter(match=f"{WORKFLOW_WORKER_HEARTBEAT_PREFIX}*")
            for key in keys:
                if redis_client.get(key):
                    return True
        return bool(redis_client.get(WORKFLOW_HEARTBEAT_KEY))
    except Exception:
        return False


def enqueue_workflow_job(
    redis_client: Any,
    payload: dict[str, Any],
    *,
    idempotency_key: str | None = None,
) -> int:
    """Serialize and durably push an autonomous workflow job onto the Redis queue.

    When `idempotency_key` is provided, duplicate submissions for the same key are
    deduplicated atomically via `SET NX EX` and return 0 without re-enqueuing.
    """
    if redis_client is None:
        raise RuntimeError("Redis client is required to enqueue workflow jobs.")

    job_payload = dict(payload)
    job_payload.setdefault("attempt", 0)
    job_payload.setdefault("max_retries", int(getattr(get_settings(), "workflow_worker_max_retries", 3)))
    job_payload.setdefault("enqueued_at", datetime.now(UTC).isoformat())
    resolved_idem = idempotency_key or (str(job_payload.get("idempotency_key") or "").strip() or None)
    if resolved_idem:
        idempotency_key = resolved_idem
        job_payload["idempotency_key"] = idempotency_key
        idem_redis_key = f"{WORKFLOW_IDEMPOTENCY_PREFIX}{idempotency_key}"
        wf_id = str(job_payload.get("workflow_id") or "")
        set_fn = getattr(redis_client, "set", None)
        if callable(set_fn):
            try:
                claimed = set_fn(idem_redis_key, wf_id or "1", nx=True, ex=_IDEMPOTENCY_TTL_SECONDS)
                if not claimed:
                    logger.info(
                        "workflow_job_deduplicated",
                        extra={"idempotency_key": idempotency_key, "workflow_id": wf_id},
                    )
                    return 0
            except TypeError:
                pass

    serialized = json.dumps(job_payload, default=str)
    return int(redis_client.rpush(WORKFLOW_QUEUE_KEY, serialized) or 0)


def claim_workflow_job(redis_client: Any, *, timeout: int = 2) -> str | None:
    """Atomically claim one job from `WORKFLOW_QUEUE_KEY` into `WORKFLOW_PROCESSING_KEY`."""
    if redis_client is None:
        return None

    # 1. Prefer atomic BLMOVE / LMOVE (Redis 6.2+)
    blmove = getattr(redis_client, "blmove", None)
    if callable(blmove):
        try:
            raw = blmove(WORKFLOW_QUEUE_KEY, WORKFLOW_PROCESSING_KEY, timeout, "LEFT", "RIGHT")
            return _decode_raw(raw) if raw is not None else None
        except Exception as exc:
            if "unknown command" not in str(exc).lower():
                raise

    lmove = getattr(redis_client, "lmove", None)
    if callable(lmove):
        try:
            raw = lmove(WORKFLOW_QUEUE_KEY, WORKFLOW_PROCESSING_KEY, "LEFT", "RIGHT")
            return _decode_raw(raw) if raw is not None else None
        except Exception as exc:
            if "unknown command" not in str(exc).lower():
                raise

    # 2. Fallback to atomic BRPOPLPUSH / RPOPLPUSH (Redis < 6.2)
    brpoplpush = getattr(redis_client, "brpoplpush", None)
    if callable(brpoplpush):
        raw = brpoplpush(WORKFLOW_QUEUE_KEY, WORKFLOW_PROCESSING_KEY, timeout=timeout)
        return _decode_raw(raw) if raw is not None else None

    rpoplpush = getattr(redis_client, "rpoplpush", None)
    if callable(rpoplpush):
        raw = rpoplpush(WORKFLOW_QUEUE_KEY, WORKFLOW_PROCESSING_KEY)
        return _decode_raw(raw) if raw is not None else None

    # 3. Minimal fake-Redis test double fallback (LPOP + RPUSH)
    raw = redis_client.lpop(WORKFLOW_QUEUE_KEY) if hasattr(redis_client, "lpop") else None
    if raw is None:
        return None
    decoded = _decode_raw(raw)
    if hasattr(redis_client, "rpush"):
        redis_client.rpush(WORKFLOW_PROCESSING_KEY, decoded)
    return decoded


def ack_workflow_job(redis_client: Any, raw_payload: str | bytes) -> int:
    """Remove an acknowledged job payload from `WORKFLOW_PROCESSING_KEY`."""
    if redis_client is None or not hasattr(redis_client, "lrem"):
        return 0
    return int(redis_client.lrem(WORKFLOW_PROCESSING_KEY, 1, raw_payload) or 0)


def acquire_job_lease(redis_client: Any, workflow_id: str, worker_id: str, ttl_seconds: int) -> bool:
    """Acquire a TTL lease for an in-flight workflow job."""
    if redis_client is None or not workflow_id:
        return True
    key = f"{WORKFLOW_LEASE_KEY_PREFIX}{workflow_id}"
    try:
        return bool(redis_client.set(key, worker_id, nx=True, ex=max(10, int(ttl_seconds))))
    except TypeError:
        if redis_client.get(key):
            return False
        redis_client.set(key, worker_id)
        return True


def renew_job_lease(redis_client: Any, workflow_id: str, worker_id: str, ttl_seconds: int) -> bool:
    """Renew an active job lease if still owned by `worker_id`."""
    if redis_client is None or not workflow_id:
        return False
    key = f"{WORKFLOW_LEASE_KEY_PREFIX}{workflow_id}"
    current = redis_client.get(key)
    if current is not None and _decode_raw(current) != worker_id:
        return False
    try:
        redis_client.set(key, worker_id, ex=max(10, int(ttl_seconds)))
    except TypeError:
        redis_client.set(key, worker_id)
    return True


def release_job_lease(redis_client: Any, workflow_id: str, worker_id: str) -> None:
    """Release a job lease only if owned by `worker_id`."""
    if redis_client is None or not workflow_id:
        return
    key = f"{WORKFLOW_LEASE_KEY_PREFIX}{workflow_id}"
    _atomic_release(redis_client, key, worker_id)


def acquire_task_lock(redis_client: Any, task_id: str, worker_id: str, ttl_seconds: int) -> bool:
    """Acquire a per-task mutual exclusion lock preventing concurrent execution of the same task."""
    if redis_client is None or not task_id:
        return True
    key = f"{WORKFLOW_TASK_LOCK_PREFIX}{task_id}"
    try:
        return bool(redis_client.set(key, worker_id, nx=True, ex=max(10, int(ttl_seconds))))
    except TypeError:
        if redis_client.get(key):
            return False
        redis_client.set(key, worker_id)
        return True


def renew_task_lock(redis_client: Any, task_id: str, worker_id: str, ttl_seconds: int) -> None:
    if redis_client is None or not task_id:
        return
    key = f"{WORKFLOW_TASK_LOCK_PREFIX}{task_id}"
    current = redis_client.get(key)
    if current is not None and _decode_raw(current) == worker_id:
        try:
            redis_client.set(key, worker_id, ex=max(10, int(ttl_seconds)))
        except TypeError:
            redis_client.set(key, worker_id)


def release_task_lock(redis_client: Any, task_id: str, worker_id: str) -> None:
    """Release a per-task lock only if owned by `worker_id`."""
    if redis_client is None or not task_id:
        return
    key = f"{WORKFLOW_TASK_LOCK_PREFIX}{task_id}"
    _atomic_release(redis_client, key, worker_id)


def _atomic_release(redis_client: Any, key: str, owner: str) -> None:
    try:
        if hasattr(redis_client, "eval"):
            redis_client.eval(_RELEASE_LOCK_LUA, 1, key, owner)
            return
    except Exception as lua_exc:
        logger.debug("workflow_lock_lua_release_fallback: %s", lua_exc)
    try:
        current = redis_client.get(key)
        if current is not None and _decode_raw(current) == owner:
            redis_client.delete(key)
    except Exception as del_exc:
        logger.debug("workflow_lock_release_skipped: %s", del_exc)


def _route_to_dlq(
    redis_client: Any,
    job_data: dict[str, Any],
    *,
    reason: str,
    raw_in_processing: str | None = None,
) -> None:
    """Move a permanently failed / retry-exhausted job into the bounded dead-letter queue."""
    dlq_record = {
        **job_data,
        "dlq_reason": redact(reason)[:500],
        "dead_lettered_at": datetime.now(UTC).isoformat(),
    }
    try:
        redis_client.rpush(WORKFLOW_DLQ_KEY, json.dumps(dlq_record, default=str))
        if hasattr(redis_client, "ltrim"):
            redis_client.ltrim(WORKFLOW_DLQ_KEY, -_DLQ_MAX_ENTRIES, -1)
    except Exception as exc:
        logger.warning("workflow_dlq_push_failed: %s", exc)
    if raw_in_processing is not None:
        ack_workflow_job(redis_client, raw_in_processing)


def _schedule_retry(
    redis_client: Any,
    job_data: dict[str, Any],
    *,
    reason: str,
    raw_in_processing: str | None = None,
    base_delay_seconds: float = 5.0,
) -> bool:
    """Schedule a job for exponential-backoff retry, or route to DLQ if retries are exhausted.

    Returns True if scheduled for retry, False if moved to dead-letter queue.
    """
    attempt = int(job_data.get("attempt", 0)) + 1
    max_retries = int(
        job_data.get("max_retries", getattr(get_settings(), "workflow_worker_max_retries", 3))
    )
    job_data["attempt"] = attempt
    job_data["last_error"] = redact(reason)[:500]
    job_data["last_attempt_at"] = datetime.now(UTC).isoformat()

    if attempt > max_retries:
        _route_to_dlq(
            redis_client,
            job_data,
            reason=f"Retries exhausted ({attempt - 1}/{max_retries}): {reason}",
            raw_in_processing=raw_in_processing,
        )
        return False

    delay = min(base_delay_seconds * (2 ** (attempt - 1)), 300.0)
    next_ts = time.time() + delay
    serialized = json.dumps(job_data, default=str)

    if hasattr(redis_client, "zadd"):
        redis_client.zadd(WORKFLOW_RETRY_KEY, {serialized: next_ts})
    else:
        redis_client.rpush(WORKFLOW_QUEUE_KEY, serialized)

    if raw_in_processing is not None:
        ack_workflow_job(redis_client, raw_in_processing)
    return True


def promote_due_retry_jobs(redis_client: Any, *, now_ts: float | None = None) -> int:
    """Move delayed retry jobs whose backoff window has elapsed back into `WORKFLOW_QUEUE_KEY`."""
    if redis_client is None or not hasattr(redis_client, "zrangebyscore"):
        return 0
    cutoff = now_ts if now_ts is not None else time.time()
    due_items = redis_client.zrangebyscore(WORKFLOW_RETRY_KEY, 0, cutoff) or []
    promoted = 0
    for item in due_items:
        removed = redis_client.zrem(WORKFLOW_RETRY_KEY, item) if hasattr(redis_client, "zrem") else 1
        if removed:
            redis_client.rpush(WORKFLOW_QUEUE_KEY, _decode_raw(item))
            promoted += 1
    return promoted


def recover_stale_workflow_jobs(redis_client: Any) -> dict[str, int]:
    """Scan `WORKFLOW_PROCESSING_KEY` for jobs whose lease expired (worker crash) and recover them."""
    stats = {"scanned": 0, "requeued": 0, "dead_lettered": 0}
    if redis_client is None or not hasattr(redis_client, "lrange"):
        return stats

    in_flight = redis_client.lrange(WORKFLOW_PROCESSING_KEY, 0, -1) or []
    stats["scanned"] = len(in_flight)
    for raw_item in in_flight:
        decoded = _decode_raw(raw_item)
        try:
            job_data = _safe_parse_job(decoded)
        except Exception as parse_exc:
            _route_to_dlq(
                redis_client,
                {"raw_payload": decoded[:500]},
                reason=f"Corrupt processing payload: {parse_exc}",
                raw_in_processing=decoded,
            )
            stats["dead_lettered"] += 1
            continue

        workflow_id = str(job_data.get("workflow_id") or "")
        lease_key = f"{WORKFLOW_LEASE_KEY_PREFIX}{workflow_id}" if workflow_id else ""
        if lease_key and redis_client.get(lease_key):
            continue  # Lease still active; worker is alive

        # Lease expired -> recover job (increment attempt or DLQ if exhausted)
        task_id = str(job_data.get("task_id") or "")
        requeued = _schedule_retry(
            redis_client,
            job_data,
            reason="Recovered after worker crash or lease expiration",
            raw_in_processing=decoded,
            base_delay_seconds=0.0,
        )
        if requeued:
            # Immediately promote zero-delay recovered jobs so they don't wait
            promote_due_retry_jobs(redis_client, now_ts=time.time() + 1.0)
            stats["requeued"] += 1
            logger.warning(
                "workflow_stale_job_recovered",
                extra={"workflow_id": workflow_id, "task_id": task_id, "attempt": job_data.get("attempt")},
            )
        else:
            stats["dead_lettered"] += 1
            logger.error(
                "workflow_stale_job_dead_lettered",
                extra={"workflow_id": workflow_id, "task_id": task_id},
            )
    return stats


def get_workflow_queue_metrics(redis_client: Any) -> dict[str, int]:
    """Return queue depth, processing depth, retry depth, and dead-letter depth."""
    metrics = {"queue_depth": 0, "processing_depth": 0, "retry_depth": 0, "dead_letter_depth": 0}
    if redis_client is None:
        return metrics
    try:
        if hasattr(redis_client, "llen"):
            metrics["queue_depth"] = int(redis_client.llen(WORKFLOW_QUEUE_KEY) or 0)
            metrics["processing_depth"] = int(redis_client.llen(WORKFLOW_PROCESSING_KEY) or 0)
            metrics["dead_letter_depth"] = int(redis_client.llen(WORKFLOW_DLQ_KEY) or 0)
        if hasattr(redis_client, "zcard"):
            metrics["retry_depth"] = int(redis_client.zcard(WORKFLOW_RETRY_KEY) or 0)
    except Exception as exc:
        logger.debug("workflow_queue_metrics_error: %s", exc)
    return metrics


def _is_retryable_workflow_error(exc: BaseException) -> bool:
    """Distinguish transient/infrastructure failures from deterministic validation errors."""
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return False
    msg = str(exc).lower()
    non_retryable_hints = (
        "not found",
        "approval",
        "plan version mismatch",
        "plan-bound diff validation failed",
        "security policy violation",
        "cancelled",
    )
    return not any(h in msg for h in non_retryable_hints)


def process_workflow_job(raw_payload: str | bytes | dict[str, Any]) -> Any:
    """Parse a workflow queue payload and execute run_autonomous_task_workflow."""
    from ai.workflows.autonomous_task_workflow import (
        AutonomousWorkflowInput,
        run_autonomous_task_workflow,
    )

    data = _safe_parse_job(raw_payload)
    workflow_id = data.pop("workflow_id", None)
    # Strip queue metadata keys before validating AutonomousWorkflowInput (extra="forbid")
    for meta_key in (
        "attempt",
        "attempts",
        "max_retries",
        "enqueued_at",
        "idempotency_key",
        "last_error",
        "last_attempt_at",
        "dead_letter_reason",
        "_claimed_by",
        "_claimed_at",
    ):
        data.pop(meta_key, None)

    input_data = AutonomousWorkflowInput.model_validate(data)
    return run_autonomous_task_workflow(input_data, workflow_id=workflow_id)


async def _heartbeat_loop(
    redis_client: Any,
    worker_id: str,
    stop_event: asyncio.Event,
    active_jobs: dict[str, str] | None = None,
    interval: float = 10.0,
    ttl: int = 30,
    heartbeat_key: str | None = None,
) -> None:
    """Maintain worker liveness keys and renew leases/locks for all active jobs."""
    settings = get_settings()
    lease_ttl = int(getattr(settings, "workflow_worker_lease_ttl_seconds", 120))
    commit_sha = getattr(settings, "app_commit_sha", None)
    worker_hb_key = heartbeat_key or _heartbeat_key_for_worker(worker_id)

    while not stop_event.is_set():
        try:
            in_flight = dict(active_jobs or {})
            payload = json.dumps(
                {
                    "worker_id": worker_id,
                    "pid": os.getpid(),
                    "hostname": socket.gethostname(),
                    "commit_sha": commit_sha,
                    "state": "busy" if in_flight else "idle",
                    "active_jobs": len(in_flight),
                    "active_workflow_ids": list(in_flight.keys()),
                    "last_heartbeat": time.time(),
                }
            )
            await asyncio.to_thread(redis_client.set, WORKFLOW_HEARTBEAT_KEY, payload, ex=ttl)
            await asyncio.to_thread(
                redis_client.set,
                worker_hb_key,
                payload,
                ex=ttl,
            )
            for wf_id, task_id in in_flight.items():
                await asyncio.to_thread(renew_job_lease, redis_client, wf_id, worker_id, lease_ttl)
                if task_id:
                    await asyncio.to_thread(renew_task_lock, redis_client, task_id, worker_id, lease_ttl)
        except Exception as exc:  # noqa: BLE001
            logger.debug("workflow_worker_heartbeat_error: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass


async def _execute_claimed_job(
    redis_client: Any,
    worker_id: str,
    raw_job: str,
    active_jobs: dict[str, str],
    semaphore: asyncio.Semaphore,
) -> None:
    """Execute a single claimed job with lease, per-task lock, retry, DLQ, and ack."""
    settings = get_settings()
    lease_ttl = int(getattr(settings, "workflow_worker_lease_ttl_seconds", 120))
    base_delay = float(getattr(settings, "workflow_worker_retry_base_delay_seconds", 5.0))

    try:
        job_data = _safe_parse_job(raw_job)
    except Exception as parse_exc:
        await asyncio.to_thread(
            _route_to_dlq,
            redis_client,
            {"raw_payload": raw_job[:500]},
            reason=f"Invalid JSON payload: {parse_exc}",
            raw_in_processing=raw_job,
        )
        semaphore.release()
        return

    workflow_id = str(job_data.get("workflow_id") or f"wf-{uuid.uuid4().hex[:8]}")
    task_id = str(job_data.get("task_id") or "")

    # 1. Acquire per-task lock so two workers never run the same task simultaneously
    lock_acquired = await asyncio.to_thread(acquire_task_lock, redis_client, task_id, worker_id, lease_ttl)
    if not lock_acquired:
        logger.info(
            "workflow_task_already_locked_skipping_duplicate",
            extra={"task_id": task_id, "workflow_id": workflow_id, "worker_id": worker_id},
        )
        await asyncio.to_thread(ack_workflow_job, redis_client, raw_job)
        semaphore.release()
        return

    lease_acquired = await asyncio.to_thread(acquire_job_lease, redis_client, workflow_id, worker_id, lease_ttl)
    if not lease_acquired:
        await asyncio.to_thread(release_task_lock, redis_client, task_id, worker_id)
        await asyncio.to_thread(ack_workflow_job, redis_client, raw_job)
        semaphore.release()
        return

    active_jobs[workflow_id] = task_id
    try:
        # Mark CLAIMED in Redis state before starting execution
        try:
            from ai.workflows.autonomous_task_workflow import (
                AutonomousWorkflowStatus,
                _persist_workflow_state_to_redis,
                get_workflow_state,
            )

            wf_state = get_workflow_state(task_id)
            if wf_state is not None and wf_state.workflow_id == workflow_id:
                wf_state.status = AutonomousWorkflowStatus.CLAIMED
                wf_state.updated_at = datetime.now(UTC).isoformat()
                _persist_workflow_state_to_redis(wf_state)
        except Exception as state_exc:
            logger.debug("workflow_claimed_state_update_skipped: %s", state_exc)

        await asyncio.to_thread(process_workflow_job, job_data)
        await asyncio.to_thread(ack_workflow_job, redis_client, raw_job)
    except Exception as exc:  # noqa: BLE001
        err_str = redact(str(exc))
        logger.exception(
            "workflow_worker_job_failed",
            extra={"workflow_id": workflow_id, "task_id": task_id, "error": err_str},
        )
        if _is_retryable_workflow_error(exc):
            requeued = await asyncio.to_thread(
                _schedule_retry,
                redis_client,
                job_data,
                reason=err_str,
                raw_in_processing=raw_job,
                base_delay_seconds=base_delay,
            )
            if requeued:
                logger.info(
                    "workflow_job_scheduled_for_retry",
                    extra={"workflow_id": workflow_id, "task_id": task_id, "attempt": job_data.get("attempt")},
                )
        else:
            await asyncio.to_thread(
                _route_to_dlq,
                redis_client,
                job_data,
                reason=f"Non-retryable workflow error: {err_str}",
                raw_in_processing=raw_job,
            )
    finally:
        active_jobs.pop(workflow_id, None)
        await asyncio.to_thread(release_job_lease, redis_client, workflow_id, worker_id)
        await asyncio.to_thread(release_task_lock, redis_client, task_id, worker_id)
        semaphore.release()


def _cleanup_worker_heartbeat(redis_client: Any, worker_hb_key: str) -> None:
    """Remove this worker's heartbeat key and clear shared heartbeat only if no other worker is active."""
    redis_client.delete(worker_hb_key)
    scan_iter = getattr(redis_client, "scan_iter", None)
    if callable(scan_iter):
        try:
            remaining = scan_iter(match=f"{WORKFLOW_WORKER_HEARTBEAT_PREFIX}*", count=20)
        except TypeError:
            remaining = scan_iter(match=f"{WORKFLOW_WORKER_HEARTBEAT_PREFIX}*")
        for key in remaining:
            if redis_client.get(key):
                return
    redis_client.delete(WORKFLOW_HEARTBEAT_KEY)


async def workflow_worker_loop(
    stop_event: asyncio.Event,
    poll_timeout: int = 2,
    *,
    max_concurrent_jobs: int | None = None,
) -> None:
    """Continuously recover stale jobs, promote due retries, and claim/execute workflow jobs."""
    settings = get_settings()
    redis_sync = get_redis()
    worker_id = generate_workflow_worker_id()
    worker_hb_key = _heartbeat_key_for_worker(worker_id)
    concurrency = max(
        1,
        int(
            max_concurrent_jobs
            if max_concurrent_jobs is not None
            else getattr(settings, "workflow_worker_max_concurrent_jobs", 1)
        ),
    )
    hb_interval = float(getattr(settings, "workflow_worker_heartbeat_interval_seconds", 20))
    hb_ttl = max(30, int(hb_interval * 3))
    shutdown_grace = float(getattr(settings, "workflow_worker_shutdown_grace_seconds", 30))

    semaphore = asyncio.Semaphore(concurrency)
    active_jobs: dict[str, str] = {}
    running_tasks: set[asyncio.Task[Any]] = set()
    last_recovery_ts = 0.0

    hb_task = asyncio.create_task(
        _heartbeat_loop(
            redis_sync,
            worker_id,
            stop_event,
            active_jobs=active_jobs,
            interval=min(10.0, hb_interval),
            ttl=hb_ttl,
            heartbeat_key=worker_hb_key,
        )
    )
    try:
        while not stop_event.is_set():
            try:
                now = time.monotonic()
                if now - last_recovery_ts >= 15.0:
                    await asyncio.to_thread(recover_stale_workflow_jobs, redis_sync)
                    await asyncio.to_thread(promote_due_retry_jobs, redis_sync)
                    last_recovery_ts = now

                await semaphore.acquire()
                if stop_event.is_set():
                    semaphore.release()
                    break

                claim_started = time.monotonic()
                raw_job = await asyncio.to_thread(claim_workflow_job, redis_sync, timeout=poll_timeout)
                if not raw_job:
                    semaphore.release()
                    if time.monotonic() - claim_started < 0.05:
                        await asyncio.sleep(0.01 if poll_timeout <= 0 else min(0.2, poll_timeout * 0.25))
                    continue

                task = asyncio.create_task(
                    _execute_claimed_job(redis_sync, worker_id, raw_job, active_jobs, semaphore)
                )
                running_tasks.add(task)
                task.add_done_callback(running_tasks.discard)
            except RedisError as exc:
                logger.warning("workflow_worker_redis_error: %s", exc)
                await asyncio.sleep(1.0)
            except Exception as exc:  # noqa: BLE001
                logger.exception("workflow_worker_loop_error: %s", exc)
                await asyncio.sleep(1.0)
    finally:
        stop_event.set()
        if running_tasks:
            logger.info(
                "workflow_worker_draining_in_flight_jobs",
                extra={"count": len(running_tasks), "grace_seconds": shutdown_grace},
            )
            done, pending = await asyncio.wait(running_tasks, timeout=shutdown_grace)
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        hb_task.cancel()
        await asyncio.gather(hb_task, return_exceptions=True)
        try:
            await asyncio.to_thread(_cleanup_worker_heartbeat, redis_sync, worker_hb_key)
        except Exception as cleanup_exc:
            logger.debug("workflow_heartbeat_cleanup_skipped: %s", cleanup_exc)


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
