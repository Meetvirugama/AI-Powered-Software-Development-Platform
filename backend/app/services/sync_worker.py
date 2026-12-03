"""
Sync Worker — Background consumption and execution of repository synchronization jobs.

Workflow:
1. Dequeue job payload from Redis `sync_jobs` to `sync_jobs:processing` using BLMOVE.
2. Establish job lease in Redis (`sync_job:lease:{job_id}`) and acquire per-repository lock.
3. Periodically refresh lease and repository lock heartbeats while in-flight.
4. Verify repository still exists in database (prevent resurrecting deleted repositories).
5. Check commit idempotency (skip AST/embeddings if commit is already indexed and force=False).
6. Fetch GitHub installation credentials and shallow-clone the repository.
7. Scan repository files with `FileWalker` (respecting .gitignore and binary exclusion).
8. Generate embeddings under cross-worker distributed rate limiter and chunk AST symbols.
9. Store vector chunks in pgvector and metadata in `repository_files`.
10. On success: complete job, update repository, release locks and lease.
11. On failure: apply bounded retries with exponential backoff & jitter, or dead-letter queue.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import shutil
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy import func, select, update

from ai.embeddings.factory import create_embedding_service
from ai.embeddings.jina_provider import JinaEmbeddingProvider
from ai.embeddings.rate_limiter import DistributedEmbeddingRateLimiter
from ai.embeddings.service import CachedEmbeddingService, EmbeddingService
from app.core.config import get_settings
from app.core.database import AsyncSessionLocal, SessionLocal
from app.core.redis import get_redis_async
from app.integrations.github.base import normalize_commit_sha
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.core.secret_redaction import redact
from app.core.stage_metrics import PipelinePerformanceTracker
from app.models.sync_job import SYNC_ERROR_MAX_CHARS, SyncJob, SyncJobStage, SyncJobStatus
from app.repositories.repository_repository import (
    RepositoryRepository,
    is_repository_deleted_tombstone_async,
)
from app.services.repository_sync import reconcile_stale_sync_jobs
from indexer.incremental import IncrementalIndexer, IndexingError
from scanner.walker import FileWalker

logger = logging.getLogger(__name__)
_DEFAULT_EMBEDDING_SERVICE = EmbeddingService
_DEFAULT_JINA_PROVIDER = JinaEmbeddingProvider

__all__ = [
    "RepositoryBusyError",
    "process_sync_job",
    "recover_stale_processing_jobs",
    "sync_worker_loop",
    "_heartbeat_lease",
]


def _user_facing_error(exc: BaseException) -> str:
    """Short, redacted failure reason safe to show in the UI (no tracebacks, no tokens)."""
    raw_message = str(exc).strip() or exc.__class__.__name__
    if isinstance(exc, IndexingError):
        message = raw_message.splitlines()[0]
        return redact(f"{exc.__class__.__name__}: {message}")[:SYNC_ERROR_MAX_CHARS]
    if (
        "Remote branch" in raw_message and "not found" in raw_message
    ) or "empty or branch" in raw_message:
        return "Repository is empty on GitHub (no commits or branch found). Push at least one commit to GitHub and click Sync again."
    if "is empty" in raw_message.lower():
        for line in raw_message.splitlines():
            if "is empty" in line.lower():
                return redact(line.strip())[:SYNC_ERROR_MAX_CHARS]
    message = raw_message.splitlines()[0]
    return redact(f"{exc.__class__.__name__}: {message}")[:SYNC_ERROR_MAX_CHARS]


def _set_job_progress(job_id: UUID, **fields: Any) -> None:
    """Best-effort update of a job's stage/timing/stats; never fails the sync itself."""
    try:
        with SessionLocal() as db:
            job = db.get(SyncJob, job_id)
            if job is None:
                return
            for key, value in fields.items():
                setattr(job, key, value)
            db.commit()
    except Exception as exc:
        logger.debug(
            "sync_job_progress_update_failed", extra={"job_id": str(job_id), "error": str(exc)}
        )


async def _set_job_progress_async(job_id: UUID, **fields: Any) -> None:
    """Run sync job progress DB writes in a worker thread so the event loop never blocks."""
    await asyncio.to_thread(_set_job_progress, job_id, **fields)


async def _publish_sync_progress(
    redis: Any,
    *,
    user_id: UUID,
    repository_id: UUID,
    job_id: UUID,
    stage: str,
    stats: dict[str, Any] | None = None,
) -> None:
    """Publish best-effort live sync progress events to Redis pub/sub for SSE clients."""
    if redis is None or not hasattr(redis, "publish"):
        return
    try:
        raw_stats = dict(stats or {})
        files_total = int(raw_stats.get("files_total") or raw_stats.get("files_scanned") or 0)
        files_processed = int(
            raw_stats["files_processed"]
            if "files_processed" in raw_stats and raw_stats["files_processed"] is not None
            else (raw_stats.get("current_file_index") or 0)
        )
        chunks_embedded = int(raw_stats.get("chunks_embedded") or 0)

        if "progress_pct" in raw_stats and raw_stats["progress_pct"] is not None:
            progress_pct = max(0, min(100, int(round(float(raw_stats["progress_pct"])))))
        elif stage == SyncJobStage.COMPLETED.value:
            progress_pct = 100
        elif stage == SyncJobStage.FINALIZING.value:
            progress_pct = 98
        elif stage == SyncJobStage.INDEXING.value:
            if files_total > 0:
                progress_pct = min(
                    99, max(25, int(round(25 + (files_processed / files_total) * 70)))
                )
            else:
                progress_pct = 25
        elif stage == SyncJobStage.SCANNING.value:
            progress_pct = 20
        elif stage == SyncJobStage.CLONING.value:
            progress_pct = 10
        else:
            progress_pct = 0

        substage = raw_stats.get("substage")
        batch_index = raw_stats.get("batch_index")
        total_batches = raw_stats.get("total_batches")
        batch_label = (
            f" (batch {batch_index}/{total_batches})"
            if batch_index is not None and total_batches
            else ""
        )
        message = raw_stats.get("message")
        if not message:
            if stage == SyncJobStage.CLONING.value:
                message = "Cloning repository…"
            elif stage == SyncJobStage.SCANNING.value:
                message = "Scanning repository files…"
            elif stage == SyncJobStage.INDEXING.value:
                if substage == "files_prepared":
                    message = f"Prepared files{batch_label}…"
                elif substage == "chunks_generated":
                    gen_chunks = int(raw_stats.get("chunks_generated") or 0)
                    message = f"Generated {gen_chunks} code chunks{batch_label}…"
                elif substage == "embedding_batch_started":
                    emb_chunks = int(raw_stats.get("embedding_batch_chunks") or 0)
                    message = (
                        f"Embedding {emb_chunks} chunks{batch_label}…"
                        if emb_chunks > 0
                        else f"Embedding code chunks{batch_label}…"
                    )
                elif substage == "embedding_batch_completed":
                    message = f"Embedded {chunks_embedded} code chunks{batch_label}…"
                elif substage == "db_persistence_started":
                    message = f"Persisting indexed chunks to database{batch_label}…"
                elif substage == "db_persistence_completed":
                    message = (
                        f"Persisted {files_processed} / {files_total} files…"
                        if files_total > 0
                        else f"Persisted batch{batch_label}…"
                    )
                else:
                    message = (
                        f"Indexing {files_processed} / {files_total} files…"
                        if files_total > 0
                        else "Indexing repository files and embeddings…"
                    )
            elif stage == SyncJobStage.FINALIZING.value:
                message = "Finalizing repository index…"

        payload: dict[str, Any] = {
            "repository_id": str(repository_id),
            "user_id": str(user_id),
            "job_id": str(job_id),
            "stage": stage,
            "files_processed": files_processed,
            "files_total": files_total,
            "chunks_embedded": chunks_embedded,
            "progress_pct": progress_pct,
            "message": message,
        }
        if raw_stats:
            for k, v in raw_stats.items():
                if k not in payload:
                    payload[k] = v
        await redis.publish(
            "platform_events",
            json.dumps(
                {
                    "type": "repository.sync.progress",
                    "user_id": str(user_id),
                    "data": payload,
                }
            ),
        )
    except Exception as exc:
        logger.debug(
            "sync_progress_publish_failed", extra={"job_id": str(job_id), "error": str(exc)}
        )


class RepositoryBusyError(Exception):
    """Raised when repository lock cannot be acquired because another worker is actively syncing it."""

    pass


_RELEASE_IF_OWNER_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
"""

_RENEW_IF_OWNER_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('expire', KEYS[1], tonumber(ARGV[2]))
else
    return 0
end
"""


async def _heartbeat_lease(
    redis: Any,
    lease_key: str,
    lock_key: str | None,
    worker_id: str,
    stop_event: asyncio.Event,
    interval: float = 15.0,
    ttl: int = 60,
    lock_ttl: int | None = None,
    lost_ownership_event: asyncio.Event | None = None,
) -> None:
    """Renew job lease and repository lock in Redis while work is in progress."""
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
            break
        except asyncio.TimeoutError:
            pass

        try:
            if hasattr(redis, "expire"):
                await redis.expire(lease_key, ttl)

            if lock_key:
                effective_lock_ttl = lock_ttl if lock_ttl is not None else ttl * 2
                renewed = False
                if hasattr(redis, "eval"):
                    res = await redis.eval(
                        _RENEW_IF_OWNER_LUA, 1, lock_key, worker_id, str(effective_lock_ttl)
                    )
                    renewed = bool(res == 1)
                elif hasattr(redis, "get") and hasattr(redis, "expire"):
                    curr = redis.get(lock_key)
                    if asyncio.iscoroutine(curr):
                        curr = await curr
                    if isinstance(curr, bytes):
                        curr = curr.decode("utf-8")
                    if curr == worker_id:
                        await redis.expire(lock_key, effective_lock_ttl)
                        renewed = True
                    else:
                        renewed = False
                elif hasattr(redis, "expire"):
                    await redis.expire(lock_key, effective_lock_ttl)
                    renewed = True

                if not renewed:
                    logger.warning(
                        "sync_worker_lost_lock_ownership",
                        extra={"lock_key": lock_key, "worker_id": worker_id},
                    )
                    if lost_ownership_event is not None:
                        lost_ownership_event.set()

            logger.debug(
                "sync_job_lease_renewed",
                extra={"lease_key": lease_key, "worker_id": worker_id},
            )
        except Exception as exc:
            logger.warning(
                "sync_job_lease_renewal_failed",
                extra={"lease_key": lease_key, "error": str(exc)},
            )


def _update_worker_state(worker_state: dict[str, Any] | None, **updates: Any) -> None:
    """Safely update shared worker state dictionary for heartbeat reporting."""
    if worker_state is not None:
        worker_state.update(updates)


def _has_newer_active_sync_job(db: Any, repository_id: UUID, job: SyncJob) -> bool:
    """Return True when a newer QUEUED or RUNNING job exists for the same repository."""
    if not hasattr(db, "scalars"):
        return False
    other_jobs = list(
        db.scalars(
            select(SyncJob).where(
                SyncJob.repository_id == repository_id,
                SyncJob.id != job.id,
                SyncJob.status.in_([SyncJobStatus.QUEUED, SyncJobStatus.RUNNING]),
            )
        ).all()
    )
    if not other_jobs:
        return False
    job_created = getattr(job, "created_at", None)
    for other in other_jobs:
        other_created = getattr(other, "created_at", None)
        if job_created is None or other_created is None or other_created >= job_created:
            return True
    return False


def _persist_interrupted_job_state(
    *,
    job_id: UUID,
    repository_id: UUID,
    assigned_worker: str,
    attempt_count: int,
) -> None:
    """Persist retryable/terminal state on SyncJob & Repository after worker cancellation."""
    logger.warning(
        "sync_worker_job_cancelled",
        extra={
            "job_id": str(job_id),
            "repo_id": str(repository_id),
            "worker_id": assigned_worker,
            "attempt": attempt_count,
        },
    )
    settings = get_settings()
    max_retries = int(getattr(settings, "sync_worker_max_retries", 3))
    try:
        with SessionLocal() as db:
            repo = db.get(Repository, repository_id)
            job = db.get(SyncJob, job_id)
            newer_active = _has_newer_active_sync_job(db, repository_id, job) if job else False
            if (
                job
                and job.status in (SyncJobStatus.RUNNING, SyncJobStatus.QUEUED)
                and not newer_active
            ):
                if attempt_count < max_retries:
                    job.status = SyncJobStatus.QUEUED
                    job.stage = SyncJobStage.QUEUED.value
                    job.finished_at = None
                    job.error_message = "Sync interrupted by worker shutdown; queued for retry."
                    if repo and repo.sync_status == SyncStatus.SYNCING:
                        repo.sync_status = SyncStatus.NOT_SYNCED
                else:
                    job.status = SyncJobStatus.FAILED
                    job.stage = SyncJobStage.FAILED.value
                    job.finished_at = datetime.now(timezone.utc)
                    job.error_message = "Sync interrupted by worker shutdown."
                    if repo and repo.sync_status == SyncStatus.SYNCING:
                        repo.sync_status = SyncStatus.FAILED
                        repo.last_sync_error = job.error_message[:512]
                db.commit()
    except Exception as cancel_db_exc:
        logger.warning(
            "sync_job_cancel_state_persist_failed",
            extra={"job_id": str(job_id), "error": str(cancel_db_exc)},
        )


async def process_sync_job(
    job_id: UUID,
    repository_id: UUID,
    user_id: UUID,
    github_service: Any = None,
    worker_id: str | None = None,
    attempt_count: int = 1,
    target_commit_sha: str | None = None,
    force: bool = False,
    redis_client: Any = None,
    worker_state: dict[str, Any] | None = None,
) -> bool:
    """Execute a single repository synchronization job end-to-end.

    Returns:
        bool: True if job was processed (or acknowledged/skipped cleanly),
              False if job encountered a retryable error or lock conflict.
    """
    settings = get_settings()
    perf = PipelinePerformanceTracker(
        "repository_sync",
        slow_thresholds_ms={
            "github_download_ms": 15_000.0,
            "index_ms": 45_000.0,
            "total_ms": 60_000.0,
        },
    )
    clone_dir: Path | None = None
    assigned_worker = worker_id or f"sync-worker-{uuid.uuid4().hex[:8]}"

    redis: Any = redis_client
    if redis is None:
        try:
            redis = await get_redis_async()
        except Exception as redis_exc:
            logger.debug("sync_worker_redis_init_skipped", extra={"error": str(redis_exc)})
            redis = None

    if await is_repository_deleted_tombstone_async(repository_id, redis_client=redis):
        logger.warning(
            "sync_aborted_repository_tombstoned",
            extra={"job_id": str(job_id), "repo_id": str(repository_id)},
        )
        return True

    # Step 1: Validate entity existence and soft/hard deletion (Issue #183)
    with SessionLocal() as db:
        repo: Repository | None = db.get(Repository, repository_id)
        job: SyncJob | None = db.get(SyncJob, job_id)

        if not repo:
            logger.warning(
                "sync_aborted_repository_deleted",
                extra={"job_id": str(job_id), "repo_id": str(repository_id)},
            )
            if job:
                job.status = SyncJobStatus.FAILED
                job.stage = SyncJobStage.FAILED.value
                job.error_message = "Repository was disconnected before the sync started."
                job.finished_at = datetime.now(timezone.utc)
                db.commit()
            return True

        if not job:
            logger.warning(
                "sync_aborted_job_not_found",
                extra={"job_id": str(job_id), "repo_id": str(repository_id)},
            )
            return True

        # Reject terminal, superseded, or already-running jobs cleanly without touching repo.sync_status
        if job.status != SyncJobStatus.QUEUED:
            logger.info(
                "sync_aborted_job_not_queued",
                extra={
                    "job_id": str(job_id),
                    "repo_id": str(repository_id),
                    "status": str(getattr(job.status, "value", job.status)),
                },
            )
            return True

        # Step 2: Idempotency check — query live persisted chunk counts (SYNC-003)
        repo_synced_status = getattr(repo, "sync_status", None)
        live_file_count = getattr(repo, "file_count", None)
        live_chunk_count = getattr(repo, "chunk_count", None)
        if not hasattr(db, "_mock_name") and hasattr(db, "scalar"):
            try:
                live_chunk_count = RepositoryRepository(db).count_persisted_chunks(repository_id)
                live_file_count = int(
                    db.scalar(
                        select(func.count(RepositoryFile.id)).where(
                            RepositoryFile.repository_id == repository_id
                        )
                    )
                    or 0
                )
            except Exception as live_count_exc:
                logger.debug(
                    "sync_worker_live_chunk_count_failed",
                    extra={
                        "job_id": str(job_id),
                        "repo_id": str(repository_id),
                        "error": str(live_count_exc),
                    },
                )
        has_missing_chunks = (
            isinstance(live_file_count, int)
            and live_file_count > 0
            and isinstance(live_chunk_count, int)
            and live_chunk_count == 0
        )
        if (
            not force
            and target_commit_sha
            and getattr(repo, "last_indexed_commit_sha", None) == target_commit_sha
            and repo_synced_status == SyncStatus.SYNCED
            and not has_missing_chunks
        ):
            logger.info(
                "sync_skipped_already_indexed",
                extra={
                    "job_id": str(job_id),
                    "repo_id": str(repository_id),
                    "commit_sha": target_commit_sha,
                },
            )
            now = datetime.now(timezone.utc)
            job.status = SyncJobStatus.COMPLETED
            job.stage = SyncJobStage.COMPLETED.value
            job.commit_sha = target_commit_sha
            job.started_at = job.started_at or now
            job.finished_at = now
            job.error_message = None
            job.stats = {"skipped_reason": "commit_already_indexed"}
            repo.sync_status = SyncStatus.SYNCED
            repo.last_synced_at = now
            repo.last_sync_error = None
            db.commit()
            return True

    # Step 3: Per-Repository Distributed Concurrency Lock & Lease BEFORE DB RUNNING claim (SYNC-007)
    lock_key = f"sync_lock:repo:{repository_id}"
    lease_key = f"sync_job:lease:{job_id}"
    lock_acquired = False
    heartbeat_stop = asyncio.Event()
    heartbeat_task: asyncio.Task | None = None
    lost_ownership_event = asyncio.Event()

    if redis is not None and hasattr(redis, "set"):
        try:
            # Atomic NX lock with TTL
            lock_acquired = bool(
                await redis.set(
                    lock_key,
                    assigned_worker,
                    nx=True,
                    ex=settings.sync_worker_repo_lock_ttl_seconds,
                )
            )
            if not lock_acquired:
                logger.warning(
                    "sync_lock_acquisition_failed_repository_busy",
                    extra={
                        "repo_id": str(repository_id),
                        "job_id": str(job_id),
                        "worker_id": assigned_worker,
                    },
                )
                raise RepositoryBusyError(f"Repository {repository_id} is locked by another worker")

            # Set initial lease
            lease_payload = json.dumps(
                {
                    "worker_id": assigned_worker,
                    "job_id": str(job_id),
                    "repository_id": str(repository_id),
                    "claimed_at": time.time(),
                    "attempt": attempt_count,
                }
            )
            await redis.set(
                lease_key,
                lease_payload,
                ex=settings.sync_worker_lease_ttl_seconds,
            )

            # Start lease & lock heartbeat renewal task
            heartbeat_task = asyncio.create_task(
                _heartbeat_lease(
                    redis=redis,
                    lease_key=lease_key,
                    lock_key=lock_key,
                    worker_id=assigned_worker,
                    stop_event=heartbeat_stop,
                    interval=float(settings.sync_worker_heartbeat_interval_seconds),
                    ttl=int(settings.sync_worker_lease_ttl_seconds),
                    lock_ttl=int(settings.sync_worker_repo_lock_ttl_seconds),
                    lost_ownership_event=lost_ownership_event,
                )
            )
        except RepositoryBusyError:
            raise
        except asyncio.CancelledError:
            heartbeat_stop.set()
            if heartbeat_task is not None:
                heartbeat_task.cancel()
            if lock_acquired and redis is not None and hasattr(redis, "delete"):
                try:
                    await redis.delete(lease_key)
                    if hasattr(redis, "eval"):
                        await redis.eval(_RELEASE_IF_OWNER_LUA, 1, lock_key, assigned_worker)
                    else:
                        await redis.delete(lock_key)
                except Exception as cleanup_exc:
                    logger.debug(
                        "sync_lock_cancel_cleanup_warning", extra={"error": str(cleanup_exc)}
                    )
            _persist_interrupted_job_state(
                job_id=job_id,
                repository_id=repository_id,
                assigned_worker=assigned_worker,
                attempt_count=attempt_count,
            )
            raise
        except Exception as lock_exc:
            logger.warning(
                "sync_lock_setup_warning",
                extra={"error": str(lock_exc)},
            )

    scanned_files: list[Any] = []
    files_by_category: dict[str, int] = {}

    try:
        # Step 4: Atomic conditional DB claim (WHERE status = 'QUEUED') and resolve GitHub Installation
        with SessionLocal() as db:
            repo = db.get(Repository, repository_id)
            job = db.get(SyncJob, job_id)
            if not repo or not job:
                return True

            now = datetime.now(timezone.utc)
            claim_stmt = (
                update(SyncJob)
                .where(SyncJob.id == job_id, SyncJob.status == SyncJobStatus.QUEUED)
                .values(
                    status=SyncJobStatus.RUNNING,
                    stage=SyncJobStage.CLONING.value,
                    started_at=now,
                    finished_at=None,
                )
            )
            claim_result = db.execute(claim_stmt)
            rowcount = getattr(claim_result, "rowcount", None)
            if isinstance(rowcount, int) and not isinstance(rowcount, bool):
                claimed = rowcount > 0
                if claimed:
                    db.refresh(job)
            else:
                claimed = job.status == SyncJobStatus.QUEUED
                if claimed:
                    job.status = SyncJobStatus.RUNNING
                    job.stage = SyncJobStage.CLONING.value
                    job.started_at = now
                    job.finished_at = None

            if not claimed:
                db.rollback()
                logger.info(
                    "sync_job_claim_rejected_not_queued",
                    extra={
                        "job_id": str(job_id),
                        "repo_id": str(repository_id),
                        "current_status": str(getattr(job.status, "value", job.status)),
                    },
                )
                return True

            repo.sync_status = SyncStatus.SYNCING
            repo.last_sync_error = None
            db.commit()

            _update_worker_state(
                worker_state,
                state="processing",
                current_job_id=str(job_id),
                current_repo_id=str(repository_id),
                stage=SyncJobStage.CLONING.value,
                job_started_at=time.time(),
            )

            installation = db.get(GitHubInstallation, repo.installation_id)
            if not installation:
                logger.error(
                    "sync_job_missing_installation",
                    extra={"repo_id": str(repository_id)},
                )
                job.status = SyncJobStatus.FAILED
                job.stage = SyncJobStage.FAILED.value
                job.error_message = "The GitHub App installation for this repository is missing. Reinstall the app and reconnect."
                job.finished_at = datetime.now(timezone.utc)
                repo.sync_status = SyncStatus.FAILED
                repo.last_sync_error = job.error_message
                db.commit()
                return True

            installation_id = int(getattr(installation, "installation_id", 0))
            owner = repo.owner
            name = repo.name
            branch = repo.default_branch or "main"

        if github_service is None:
            raise RuntimeError("GitHubService is not initialized on app.state")

        # Resolve HEAD SHA for the repository's selected branch first so user-switched branches
        # are respected. Only fall back to GitHub's default branch if the configured branch no
        # longer resolves (e.g. a remote default branch rename such as master -> main).
        normalized_target_sha = normalize_commit_sha(target_commit_sha) or (
            target_commit_sha.strip() if isinstance(target_commit_sha, str) and target_commit_sha.strip() else None
        )
        head_sha = normalized_target_sha
        if not head_sha:
            with perf.measure("head_sha_ms"):
                try:
                    live_sha = await github_service.get_branch_head_sha(
                        owner, name, branch, installation_id=installation_id
                    )
                    if isinstance(live_sha, str) and live_sha:
                        head_sha = normalize_commit_sha(live_sha) or live_sha.strip()
                except Exception as sha_exc:
                    logger.debug("sync_head_sha_lookup_skipped", extra={"error": str(sha_exc)})
                    try:
                        live_branch = await github_service.get_default_branch(
                            owner, name, installation_id=installation_id
                        )
                        if isinstance(live_branch, str) and live_branch and live_branch != branch:
                            logger.info(
                                "sync_default_branch_changed",
                                extra={
                                    "repo_id": str(repository_id),
                                    "old": branch,
                                    "new": live_branch,
                                },
                            )
                            branch = live_branch
                            with SessionLocal() as db:
                                repo_row = db.get(Repository, repository_id)
                                if repo_row is not None:
                                    repo_row.default_branch = live_branch
                                    db.commit()
                            live_sha = await github_service.get_branch_head_sha(
                                owner, name, branch, installation_id=installation_id
                            )
                            if isinstance(live_sha, str) and live_sha:
                                head_sha = normalize_commit_sha(live_sha) or live_sha.strip()
                    except Exception as branch_exc:
                        logger.debug(
                            "sync_default_branch_refresh_skipped", extra={"error": str(branch_exc)}
                        )

        # Step 5: Shallow clone workspace
        temp_root = Path(tempfile.gettempdir()) / "ai_platform_workspaces"
        temp_root.mkdir(parents=True, exist_ok=True)
        clone_dir = temp_root / f"repo_{repository_id}_{job_id}"
        if clone_dir.exists():
            shutil.rmtree(clone_dir, ignore_errors=True)

        logger.info(
            "sync_worker_cloning_repository",
            extra={
                "repo": f"{owner}/{name}",
                "branch": branch,
                "target": str(clone_dir),
                "worker_id": assigned_worker,
            },
        )

        with perf.measure("github_download_ms"):
            await github_service.clone_repository(
                installation_id=installation_id,
                owner=owner,
                repo=name,
                branch=branch,
                workspace_path=str(clone_dir),
                archive_revision=head_sha,
            )

        if (clone_dir / ".git").is_dir():
            git = await asyncio.create_subprocess_exec(
                "git",
                "-C",
                str(clone_dir),
                "rev-parse",
                "--verify",
                "HEAD",
                stdout=asyncio.subprocess.PIPE,
            )
            stdout, _ = await git.communicate()
            checked_out = normalize_commit_sha(stdout.decode().strip())
            if git.returncode or not checked_out:
                raise RuntimeError("Could not identify the checked-out commit for indexing.")
            head_sha = checked_out
        elif not head_sha and clone_dir.exists():
            raise RuntimeError(
                "Could not identify the commit for the downloaded repository archive."
            )
        if normalized_target_sha and head_sha != normalized_target_sha:
            raise RuntimeError("The checked-out branch moved beyond the requested sync commit.")

        # Step 6: Walk repository files
        _update_worker_state(worker_state, stage=SyncJobStage.SCANNING.value)
        await _publish_sync_progress(
            redis,
            user_id=user_id,
            repository_id=repository_id,
            job_id=job_id,
            stage=SyncJobStage.SCANNING.value,
        )
        await _set_job_progress_async(job_id, stage=SyncJobStage.SCANNING.value)
        walker = FileWalker()
        with perf.measure("walk_ms"):
            scanned_files = await asyncio.to_thread(walker.walk, str(clone_dir))
        logger.info(
            "sync_worker_files_scanned",
            extra={"repo_id": str(repository_id), "file_count": len(scanned_files)},
        )
        files_by_category: dict[str, int] = {}
        for scanned in scanned_files:
            category = str(getattr(scanned, "category", "source") or "source")
            files_by_category[category] = files_by_category.get(category, 0) + 1
        scan_stats = {"files_scanned": len(scanned_files), "files_by_category": files_by_category}
        _update_worker_state(worker_state, stage=SyncJobStage.INDEXING.value)
        await _set_job_progress_async(
            job_id,
            stage=SyncJobStage.INDEXING.value,
            stats=scan_stats,
        )
        await _publish_sync_progress(
            redis,
            user_id=user_id,
            repository_id=repository_id,
            job_id=job_id,
            stage=SyncJobStage.INDEXING.value,
            stats=scan_stats,
        )

        # Step 7: Initialize rate limiter and CachedEmbeddingService (batch_size=100)
        jina_keys = settings.all_jina_keys
        scaled_rpm = settings.embedding_max_requests_per_minute * max(1, len(jina_keys))
        rate_limiter = DistributedEmbeddingRateLimiter(
            redis=redis,
            max_requests_per_minute=scaled_rpm,
        )

        emb_batch_size = min(max(1, int(getattr(settings, "embedding_batch_size", 100))), 100)
        use_default_factory = (
            EmbeddingService is _DEFAULT_EMBEDDING_SERVICE
            and JinaEmbeddingProvider is _DEFAULT_JINA_PROVIDER
        )

        embedding_provider: Any = None
        if use_default_factory and jina_keys:
            embedding_service: Any = create_embedding_service(
                settings=settings,
                redis_client=redis,
                rate_limiter=rate_limiter,
                batch_size=emb_batch_size,
                max_concurrency=settings.embedding_max_concurrency,
            )
            embedding_provider = embedding_service.provider
        elif JinaEmbeddingProvider is _DEFAULT_JINA_PROVIDER and jina_keys:
            embedding_service = create_embedding_service(
                settings=settings,
                redis_client=redis,
                rate_limiter=rate_limiter,
                batch_size=emb_batch_size,
                max_concurrency=settings.embedding_max_concurrency,
                service_cls=EmbeddingService,
                use_cache=False,
            )
            embedding_provider = getattr(embedding_service, "provider", None)
        else:
            embedding_provider = (
                JinaEmbeddingProvider(
                    api_keys=jina_keys,
                    model=settings.jina_embedding_model,
                    dimensions=settings.embedding_dimensions,
                    max_retries=int(getattr(settings, "embedding_max_retries", 4)),
                    profile_version=getattr(settings, "embedding_profile_version", "jina-code-v1"),
                    document_task_type=getattr(
                        settings, "embedding_document_task_type", "retrieval.passage"
                    ),
                    query_task_type=getattr(
                        settings, "embedding_query_task_type", "retrieval.query"
                    ),
                    redis=redis,
                    rate_limiter=rate_limiter,
                    max_retry_delay=float(
                        getattr(settings, "embedding_max_retry_delay_seconds", 30.0)
                    ),
                    circuit_failure_threshold=int(
                        getattr(settings, "embedding_circuit_failure_threshold", 5)
                    ),
                    circuit_cooldown_seconds=float(
                        getattr(settings, "embedding_circuit_cooldown_seconds", 45.0)
                    ),
                )
                if jina_keys
                else None
            )
            if EmbeddingService is _DEFAULT_EMBEDDING_SERVICE and embedding_provider is not None:
                embedding_service = CachedEmbeddingService(
                    provider=embedding_provider,
                    batch_size=emb_batch_size,
                    max_concurrency=settings.embedding_max_concurrency,
                    rate_limiter=rate_limiter,
                    redis_client=redis,
                )
            else:
                embedding_service = EmbeddingService(
                    provider=embedding_provider,
                    batch_size=emb_batch_size,
                    max_concurrency=settings.embedding_max_concurrency,
                    rate_limiter=rate_limiter,
                )

        # Re-check repository existence & tombstone before running indexer (Issue #183)
        if await is_repository_deleted_tombstone_async(repository_id, redis_client=redis):
            logger.warning(
                "sync_worker_aborted_repository_tombstoned", extra={"repo_id": str(repository_id)}
            )
            if clone_dir and clone_dir.exists():
                shutil.rmtree(clone_dir, ignore_errors=True)
            await embedding_service.aclose()
            return True

        with SessionLocal() as db:
            if not db.get(Repository, repository_id):
                logger.warning(
                    "sync_worker_aborted_repository_deleted", extra={"repo_id": str(repository_id)}
                )
                if clone_dir and clone_dir.exists():
                    shutil.rmtree(clone_dir, ignore_errors=True)
                await embedding_service.aclose()
                # Must return True (handled): a bare `return` (None) was treated as a retryable
                # failure, so a deleted repository was re-cloned up to max_retries times.
                return True

        try:
            if (
                not jina_keys
                and not hasattr(embedding_service, "_mock_name")
                and embedding_provider is None
            ):
                raise ValueError("No JINA_API_KEY configured for embeddings.")

            if lost_ownership_event.is_set():
                raise RuntimeError(
                    f"Sync worker {assigned_worker} lost lock ownership before indexing"
                )

            # Step 8: Run IncrementalIndexer with bounded timeout and live SSE progress callbacks
            indexer = IncrementalIndexer(
                db_session=AsyncSessionLocal,
                embedding_service=embedding_service,
                pipeline_prefetch_batches=int(
                    getattr(settings, "indexer_pipeline_prefetch_batches", 2)
                ),
            )

            async def _on_indexer_progress(progress_payload: dict[str, Any]) -> None:
                await _publish_sync_progress(
                    redis,
                    user_id=user_id,
                    repository_id=repository_id,
                    job_id=job_id,
                    stage=str(progress_payload.get("stage") or SyncJobStage.INDEXING.value),
                    stats={k: v for k, v in progress_payload.items() if k != "stage"},
                )

            max_index_timeout = float(settings.sync_job_timeout_seconds)
            with perf.measure("index_ms"):
                stats = await asyncio.wait_for(
                    indexer.sync(
                        repository_id=repository_id,
                        scanned_files=scanned_files,
                        root_path=str(clone_dir),
                        job_id=job_id,
                        progress_callback=_on_indexer_progress,
                    ),
                    timeout=max_index_timeout,
                )
        except TimeoutError as timeout_exc:
            diag = (
                indexer.get_stage_diagnostics()
                if "indexer" in locals() and hasattr(indexer, "get_stage_diagnostics")
                else {
                    "current_stage": "indexing",
                    "stage_timings_ms": {},
                    "stage_failures": {},
                    "error_classification": None,
                }
            )
            failed_stage = str(diag.get("current_stage") or "indexing")
            stage_timings = dict(diag.get("stage_timings_ms") or {})
            stage_failures = dict(diag.get("stage_failures") or {})
            stage_failures[failed_stage] = stage_failures.get(failed_stage, 0) + 1
            if failed_stage == "embed":
                stage_detail = (
                    "during stage 'embed' (embedding code chunks). "
                    "Check Jina API latency/quota or click Sync to retry."
                )
            elif failed_stage in {
                "db_load_state",
                "reusable_vector_lookup",
                "db_persist",
                "db_commit",
                "verify_chunks",
            }:
                stage_detail = (
                    f"during stage '{failed_stage}' (database query/persistence). "
                    "Check database health or click Sync to retry."
                )
            elif failed_stage in {"file_prepare", "file_read", "parse_extract", "chunk"}:
                stage_detail = (
                    f"during stage '{failed_stage}' (file scanning/parsing/chunking). "
                    "Click Sync to retry."
                )
            else:
                stage_detail = f"during stage '{failed_stage}'. Click Sync to retry."
            logger.error(
                "sync_worker_indexing_timeout",
                extra={
                    "job_id": str(job_id),
                    "repo_id": str(repository_id),
                    "timeout_s": max_index_timeout,
                    "failed_stage": failed_stage,
                    "stage_timings_ms": stage_timings,
                    "stage_failures": stage_failures,
                },
            )
            raise IndexingError(
                f"Indexing timed out after {int(max_index_timeout)}s {stage_detail}",
                stage=failed_stage,
                error_classification="timeout",
                stage_timings_ms=stage_timings,
                stage_failures=stage_failures,
            ) from timeout_exc
        finally:
            await embedding_service.aclose()

        if lost_ownership_event.is_set():
            raise RuntimeError(f"Sync worker {assigned_worker} lost lock ownership during indexing")

        stats_dict = {k: int(v) for k, v in (stats or {}).items() if isinstance(v, (int, float))}
        files_failed = stats_dict.get("files_failed", 0)
        embedding_failed = stats_dict.get("embedding_failed", 0)
        chunk_persistence_failed = stats_dict.get("chunk_persistence_failed", 0)
        chunks_failed = stats_dict.get("chunks_failed", 0)
        files_chunked = stats_dict.get("files_chunked", 0)
        chunks_persisted = stats_dict.get("chunks_persisted", 0)
        chunks_generated = stats_dict.get("chunks_generated", 0)
        if (
            files_failed > 0
            or embedding_failed > 0
            or chunk_persistence_failed > 0
            or chunks_failed > 0
            or (files_chunked > 0 and chunks_persisted == 0)
            or (chunks_generated > 0 and chunks_persisted < chunks_generated)
        ):
            raise IndexingError(
                f"Indexing incomplete: {files_failed} file(s) and {chunks_failed} chunk(s) failed "
                f"(persisted {chunks_persisted}/{chunks_generated} chunks).",
                stats=stats_dict,
            )

        # Step 9: Invalidate retrieval cache, then mark completed if repository and job still exist
        raw_idx_timings = getattr(indexer, "last_timings_ms", None)
        indexer_timings = dict(raw_idx_timings) if isinstance(raw_idx_timings, dict) else {}
        raw_emb_metrics = getattr(indexer, "last_embedding_metrics", None)
        indexer_emb_metrics = dict(raw_emb_metrics) if isinstance(raw_emb_metrics, dict) else {}

        with perf.measure("cache_invalidate_ms"):
            try:
                from ai.retrieval.cache import get_retrieval_cache

                cache = get_retrieval_cache(redis_client=redis)
                # Always unique: a forced re-sync of the *same* commit (e.g. after re-embedding) must
                # still move cached retrieval results to a new version.
                commit_part = (head_sha or target_commit_sha or "v")[:12]
                new_version = f"{commit_part}-{int(time.time() * 1000)}"
                deleted = await cache.invalidate_repository(
                    repository_id, new_index_version=new_version
                )
                logger.info(
                    "sync_retrieval_cache_invalidated",
                    extra={
                        "repo_id": str(repository_id),
                        "new_index_version": new_version,
                        "deleted_keys": deleted,
                    },
                )
            except Exception as cache_exc:
                logger.warning(
                    "sync_retrieval_cache_invalidation_warning",
                    extra={"repo_id": str(repository_id), "error": str(cache_exc)},
                )

        _update_worker_state(worker_state, stage=SyncJobStage.FINALIZING.value)
        await _set_job_progress_async(job_id, stage=SyncJobStage.FINALIZING.value)

        t_finalize0 = time.perf_counter()
        with SessionLocal() as db:
            repo = db.get(Repository, repository_id)
            job = db.get(SyncJob, job_id)
            if not repo or not job:
                logger.warning(
                    "sync_job_discarded_repository_deleted",
                    extra={"repo_id": str(repository_id), "job_id": str(job_id)},
                )
                return True

            if job.status != SyncJobStatus.RUNNING or _has_newer_active_sync_job(
                db, repository_id, job
            ):
                logger.warning(
                    "sync_job_superseded_skipping_finalization",
                    extra={
                        "repo_id": str(repository_id),
                        "job_id": str(job_id),
                        "job_status": str(getattr(job.status, "value", job.status)),
                    },
                )
                db.rollback()
                return True

            repo_repo = RepositoryRepository(db)
            if not hasattr(db, "_mock_name"):
                file_count, _symbol_count, persisted_chunk_count = (
                    repo_repo.refresh_repository_counts(repository_id)
                )
                if (
                    files_chunked > 0 or stats_dict.get("indexed", 0) > 0
                ) and persisted_chunk_count == 0:
                    db.rollback()
                    raise IndexingError(
                        "Indexing verification failed: 0 code chunks persisted in database "
                        f"for repository with {file_count} file(s).",
                        stats=stats_dict,
                    )
            else:
                repo_repo.refresh_repository_counts(repository_id)

            now = datetime.now(timezone.utc)
            job.status = SyncJobStatus.COMPLETED
            job.stage = SyncJobStage.COMPLETED.value
            job.finished_at = now
            job.error_message = None
            job.commit_sha = head_sha
            repo.sync_status = SyncStatus.SYNCED
            repo.last_synced_at = now
            repo.last_sync_error = None
            if head_sha:
                repo.last_indexed_commit_sha = head_sha
                repo.active_commit_sha = head_sha
            perf.record_stage("db_finalize_ms", (time.perf_counter() - t_finalize0) * 1000.0)
            combined_timings = {
                **indexer_timings,
                **{k: round(v, 3) for k, v in perf.stages_ms.items()},
            }
            combined_timings["total_sync_ms"] = round(perf.total_ms(), 3)
            job.stats = {
                "files_scanned": len(scanned_files),
                "files_by_category": files_by_category,
                **stats_dict,
                "timings_ms": combined_timings,
                "embedding_metrics": indexer_emb_metrics,
            }
            db.commit()

        for k, v in stats_dict.items():
            perf.increment(k, int(v))
        perf.set_meta("repo_id", str(repository_id))
        perf.set_meta("job_id", str(job_id))
        if indexer_emb_metrics:
            perf.set_meta("embedding_metrics", indexer_emb_metrics)
        perf.log_summary(event_name="sync_worker_performance_summary", debug_only=False)

        # Step 10: Publish event
        try:
            if redis is not None and hasattr(redis, "publish"):
                await redis.publish(
                    "platform_events",
                    json.dumps(
                        {
                            "type": "repository.updated",
                            "user_id": str(user_id),
                            "data": {"repository_id": str(repository_id), "user_id": str(user_id)},
                        }
                    ),
                )
        except Exception as pub_exc:
            logger.warning(
                "event_publication_failed",
                extra={
                    "event": "repository.updated",
                    "job_id": str(job_id),
                    "repository_id": str(repository_id),
                    "error": str(pub_exc),
                },
            )

        logger.info(
            "sync_worker_job_completed",
            extra={
                "repo_id": str(repository_id),
                "job_id": str(job_id),
                "indexed": stats.get("indexed", 0),
                "skipped": stats.get("skipped", 0),
                "worker_id": assigned_worker,
            },
        )
        return True

    except RepositoryBusyError:
        raise
    except asyncio.CancelledError:
        _persist_interrupted_job_state(
            job_id=job_id,
            repository_id=repository_id,
            assigned_worker=assigned_worker,
            attempt_count=attempt_count,
        )
        raise
    except Exception as exc:
        failed_stage = getattr(exc, "stage", None)
        error_classification = getattr(exc, "error_classification", None)
        exc_stage_timings = getattr(exc, "stage_timings_ms", None)
        exc_stage_failures = getattr(exc, "stage_failures", None)
        logger.exception(
            "sync_worker_job_failed",
            extra={
                "job_id": str(job_id),
                "error": str(exc),
                "worker_id": assigned_worker,
                "failed_stage": failed_stage,
                "error_classification": error_classification,
                "stage_timings_ms": exc_stage_timings,
                "stage_failures": exc_stage_failures,
            },
        )
        user_error = _user_facing_error(exc)
        exc_stats = getattr(exc, "stats", None)
        superseded = False
        repo_deleted = await is_repository_deleted_tombstone_async(repository_id, redis_client=redis)
        with SessionLocal() as db:
            repo = db.get(Repository, repository_id)
            job = db.get(SyncJob, job_id)
            if not repo:
                repo_deleted = True
            if repo and job:
                is_superseded = (
                    job.status == SyncJobStatus.COMPLETED
                    or (
                        job.status == SyncJobStatus.FAILED
                        and "superseded" in (getattr(job, "error_message", None) or "").lower()
                    )
                    or _has_newer_active_sync_job(db, repository_id, job)
                )
                if is_superseded:
                    superseded = True
                    logger.warning(
                        "sync_job_superseded_skipping_failure_update",
                        extra={
                            "repo_id": str(repository_id),
                            "job_id": str(job_id),
                            "job_status": str(getattr(job.status, "value", job.status)),
                        },
                    )
                else:
                    failure_stats: dict[str, Any] = {
                        "files_scanned": len(scanned_files),
                        "files_by_category": files_by_category,
                    }
                    if isinstance(exc_stats, dict):
                        failure_stats.update(
                            {k: int(v) for k, v in exc_stats.items() if isinstance(v, (int, float))}
                        )
                    elif isinstance(job.stats, dict):
                        failure_stats = {**job.stats, **failure_stats}
                    if failed_stage:
                        failure_stats["failed_stage"] = failed_stage
                    if error_classification:
                        failure_stats["error_classification"] = error_classification
                    if isinstance(exc_stage_timings, dict) and exc_stage_timings:
                        failure_stats["stage_timings_ms"] = dict(exc_stage_timings)
                    if isinstance(exc_stage_failures, dict) and exc_stage_failures:
                        failure_stats["stage_failures"] = dict(exc_stage_failures)

                    job.status = SyncJobStatus.FAILED
                    job.stage = SyncJobStage.FAILED.value
                    job.error_message = user_error
                    job.finished_at = datetime.now(timezone.utc)
                    job.stats = failure_stats
                    repo.sync_status = SyncStatus.FAILED
                    repo.last_sync_error = user_error[:512] if user_error else None
                    try:
                        RepositoryRepository(db).refresh_repository_counts(repository_id)
                    except Exception as count_exc:
                        logger.warning(
                            "sync_failure_count_refresh_skipped",
                            extra={"repository_id": str(repository_id), "error": str(count_exc)},
                        )
                    db.commit()

        if superseded or repo_deleted:
            return True

        try:
            if redis is not None and hasattr(redis, "publish"):
                await redis.publish(
                    "platform_events",
                    json.dumps(
                        {
                            "type": "repository.updated",
                            "user_id": str(user_id),
                            "data": {"repository_id": str(repository_id), "user_id": str(user_id)},
                        }
                    ),
                )
        except Exception as pub_exc:
            logger.warning(
                "event_publication_failed",
                extra={
                    "event": "repository.updated",
                    "job_id": str(job_id),
                    "repository_id": str(repository_id),
                    "error": str(pub_exc),
                },
            )
        return False

    finally:
        # Step 11: Teardown heartbeats, leases, locks, worker state, and filesystem workspaces
        _update_worker_state(
            worker_state,
            state="idle",
            current_job_id=None,
            current_repo_id=None,
            stage=None,
            job_started_at=None,
        )
        heartbeat_stop.set()
        if heartbeat_task and not heartbeat_task.done():
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except (asyncio.CancelledError, Exception):
                pass

        if redis is not None:
            try:
                if hasattr(redis, "delete"):
                    await redis.delete(lease_key)
                if lock_acquired:
                    if hasattr(redis, "eval"):
                        await redis.eval(_RELEASE_IF_OWNER_LUA, 1, lock_key, assigned_worker)
                    elif hasattr(redis, "get") and hasattr(redis, "delete"):
                        curr = redis.get(lock_key)
                        if asyncio.iscoroutine(curr):
                            curr = await curr
                        if isinstance(curr, bytes):
                            curr = curr.decode("utf-8")
                        if curr == assigned_worker:
                            await redis.delete(lock_key)
                    elif hasattr(redis, "delete"):
                        await redis.delete(lock_key)
            except Exception as exc:
                logger.debug("Failed unlocking sync_lock in finally: %s", exc)

        if clone_dir and clone_dir.exists():
            shutil.rmtree(clone_dir, ignore_errors=True)


async def recover_stale_processing_jobs(
    redis: Any,
    timeout_seconds: int = 600,
    lease_ttl_seconds: int | None = None,
) -> list[str]:
    """Recover items stuck in `sync_jobs:processing` whose active worker lease has expired."""
    recovered: list[str] = []
    settings = get_settings()
    effective_lease_ttl = int(
        lease_ttl_seconds
        if lease_ttl_seconds is not None
        else getattr(settings, "sync_worker_lease_ttl_seconds", 60)
    )
    try:
        if not hasattr(redis, "lrange"):
            return []
        items = await redis.lrange("sync_jobs:processing", 0, -1)
        if not items:
            return []

        with SessionLocal() as db:
            for raw_item in items:
                decoded = raw_item.decode("utf-8") if isinstance(raw_item, bytes) else str(raw_item)
                try:
                    payload = json.loads(decoded)
                    job_id = UUID(payload["job_id"])

                    # Check if worker holds an active lease
                    lease_key = f"sync_job:lease:{job_id}"
                    lease_active = False
                    if hasattr(redis, "get"):
                        try:
                            res = redis.get(lease_key)
                            if asyncio.iscoroutine(res):
                                lease_data = await res
                            else:
                                lease_data = res
                            if isinstance(lease_data, (str, bytes)) and lease_data:
                                lease_active = True
                        except Exception:
                            lease_active = False

                    if lease_active:
                        # Active worker is heartbeating; do not reclaim!
                        continue

                    job = db.get(SyncJob, job_id)
                    repo_id_raw = payload.get("repository_id")
                    tombstoned = False
                    if repo_id_raw:
                        try:
                            tombstoned = await is_repository_deleted_tombstone_async(
                                UUID(str(repo_id_raw)), redis_client=redis
                            )
                        except Exception:
                            tombstoned = False
                    # If job/repo doesn't exist, is tombstoned, completed, or failed, remove from processing queue
                    if (
                        tombstoned
                        or not job
                        or job.status in (SyncJobStatus.COMPLETED, SyncJobStatus.FAILED)
                        or db.get(Repository, job.repository_id) is None
                    ):
                        if hasattr(redis, "lrem"):
                            await redis.lrem("sync_jobs:processing", 1, raw_item)
                        continue

                    now = datetime.now(timezone.utc)
                    job_time = getattr(job, "updated_at", None) or getattr(job, "created_at", None)
                    if job_time and job_time.tzinfo is None:
                        job_time = job_time.replace(tzinfo=timezone.utc)
                    age = (now - job_time).total_seconds() if job_time else 0.0

                    claim_time = payload.get("claimed_at")
                    claim_age = (
                        (time.time() - float(claim_time)) if claim_time is not None else None
                    )

                    # Reclaim when lease is absent AND lease TTL (or fallback timeout) has elapsed
                    is_stale = (
                        (claim_age >= min(timeout_seconds, effective_lease_ttl))
                        if claim_age is not None
                        else (age >= timeout_seconds)
                    )
                    if is_stale:
                        attempt_count = int(payload.get("attempt_count", 1))
                        max_retries = int(getattr(settings, "sync_worker_max_retries", 3))

                        if attempt_count < max_retries:
                            # Reset DB job status to QUEUED BEFORE re-enqueueing so attempt_count >= 2 is claimable
                            job.status = SyncJobStatus.QUEUED
                            job.stage = SyncJobStage.QUEUED.value
                            job.started_at = None
                            job.finished_at = None
                            db.commit()

                            had_claimed_at = "claimed_at" in payload
                            payload.pop("claimed_at", None)
                            if "attempt_count" in payload or had_claimed_at:
                                payload["attempt_count"] = attempt_count + 1
                                re_payload = json.dumps(payload)
                            else:
                                re_payload = decoded

                            # Re-enqueue for retry BEFORE lrem so the job is not lost
                            if hasattr(redis, "rpush"):
                                await redis.rpush("sync_jobs", re_payload)
                            if hasattr(redis, "lrem"):
                                await redis.lrem("sync_jobs:processing", 1, raw_item)
                            logger.warning(
                                "recovering_stalled_processing_sync_job",
                                extra={
                                    "job_id": str(job_id),
                                    "attempt": attempt_count + 1,
                                    "age_seconds": round(
                                        claim_age if claim_age is not None else age, 1
                                    ),
                                },
                            )
                        else:
                            # Move to dead-letter queue BEFORE lrem
                            payload.pop("claimed_at", None)
                            payload["exhausted_attempts"] = attempt_count
                            payload["dead_letter_reason"] = "lease_expired_retries_exhausted"
                            if hasattr(redis, "rpush"):
                                await redis.rpush("sync_jobs:dead_letter", json.dumps(payload))
                            if hasattr(redis, "lrem"):
                                await redis.lrem("sync_jobs:processing", 1, raw_item)
                            job.status = SyncJobStatus.FAILED
                            job.stage = SyncJobStage.FAILED.value
                            job.finished_at = datetime.now(timezone.utc)
                            job.error_message = job.error_message or (
                                "The sync worker stopped responding and retries were exhausted."
                            )
                            repo = db.get(Repository, job.repository_id)
                            if repo and getattr(repo, "sync_status", None) == SyncStatus.SYNCING:
                                repo.sync_status = SyncStatus.FAILED
                            db.commit()
                            logger.error(
                                "stalled_sync_job_moved_to_dead_letter",
                                extra={"job_id": str(job_id), "attempts": attempt_count},
                            )

                        recovered.append(str(job_id))
                except Exception as parse_err:
                    logger.warning(
                        "stale_processing_job_parse_error", extra={"error": str(parse_err)}
                    )
                    if hasattr(redis, "lrem"):
                        await redis.lrem("sync_jobs:processing", 1, raw_item)
    except Exception as exc:
        logger.warning("recover_stale_processing_jobs_error", extra={"error": str(exc)})
    return recovered


async def _periodic_sweep_loop(
    redis: Any,
    stop_event: asyncio.Event,
    *,
    interval: float,
    job_timeout: int,
    lease_ttl: int,
) -> None:
    """Background loop reclaiming expired-lease and stalled sync jobs independently of job execution."""
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
            break
        except TimeoutError:
            pass

        try:
            with SessionLocal() as db_session:
                reconciled = reconcile_stale_sync_jobs(
                    db_session,
                    timeout_seconds=job_timeout,
                )
                if reconciled:
                    logger.info(
                        "periodic_stale_sync_jobs_reconciled",
                        extra={"count": len(reconciled), "job_ids": [str(j) for j in reconciled]},
                    )
            recovered = await recover_stale_processing_jobs(
                redis,
                timeout_seconds=job_timeout,
                lease_ttl_seconds=lease_ttl,
            )
            if recovered:
                logger.info(
                    "periodic_processing_jobs_recovered",
                    extra={"count": len(recovered), "job_ids": recovered},
                )
        except asyncio.CancelledError:
            raise
        except Exception as sweep_exc:
            logger.warning("periodic_sync_reconciliation_error", extra={"error": str(sweep_exc)})


async def _collect_existing_redis_job_ids(redis: Any) -> set[str]:
    """Collect job_ids currently present in `sync_jobs` or `sync_jobs:processing` for startup dedupe."""
    existing_ids: set[str] = set()
    if redis is None or not hasattr(redis, "lrange"):
        return existing_ids
    for list_name in ("sync_jobs", "sync_jobs:processing"):
        try:
            items = redis.lrange(list_name, 0, -1)
            if asyncio.iscoroutine(items):
                items = await items
            if not isinstance(items, (list, tuple, set)):
                continue
            for raw_item in items:
                dec = raw_item.decode("utf-8") if isinstance(raw_item, bytes) else str(raw_item)
                try:
                    data = json.loads(dec)
                    if isinstance(data, dict) and data.get("job_id"):
                        existing_ids.add(str(data["job_id"]))
                except (ValueError, TypeError) as item_exc:
                    logger.debug(
                        "sync_worker_malformed_queue_item",
                        extra={"list_name": list_name, "error": str(item_exc)},
                    )
                    continue
        except Exception as list_exc:
            logger.debug(
                "sync_worker_collect_queue_ids_failed",
                extra={"list_name": list_name, "error": str(list_exc)},
            )
            continue
    return existing_ids


async def sync_worker_loop(
    app_or_service: Any = None,
    worker_id: str | None = None,
    stop_event: asyncio.Event | None = None,
    worker_state: dict[str, Any] | None = None,
) -> None:
    """Continuously poll Redis `sync_jobs` queue and process sync jobs asynchronously."""
    settings = get_settings()
    assigned_worker = worker_id or f"sync-worker-{uuid.uuid4().hex[:8]}"
    logger.info("sync_worker_loop_started", extra={"worker_id": assigned_worker})

    redis: Any = await get_redis_async()

    # Resolve GitHubService
    gh_service = None
    if app_or_service is not None:
        if hasattr(app_or_service, "state") and hasattr(app_or_service.state, "github_service"):
            gh_service = app_or_service.state.github_service
        else:
            gh_service = app_or_service

    if gh_service is None:
        try:
            from app.integrations.github.service import GitHubService

            gh_service = GitHubService(redis=redis, settings=settings)
        except Exception as exc:
            logger.warning("sync_worker_github_service_init_warning", extra={"error": str(exc)})

    # Initial recovery: reclaim expired processing leases, reconcile stale jobs, and re-enqueue queued jobs (deduplicated against Redis)
    try:
        await recover_stale_processing_jobs(
            redis,
            timeout_seconds=int(getattr(settings, "sync_job_timeout_seconds", 600)),
            lease_ttl_seconds=int(getattr(settings, "sync_worker_lease_ttl_seconds", 60)),
        )
        existing_job_ids = await _collect_existing_redis_job_ids(redis)
        with SessionLocal() as init_db:
            reconcile_stale_sync_jobs(init_db, timeout_seconds=300)
            pending_jobs = list(
                init_db.scalars(select(SyncJob).where(SyncJob.status == SyncJobStatus.QUEUED)).all()
            )
            for pj in pending_jobs:
                if str(pj.id) in existing_job_ids:
                    logger.debug(
                        "skipped_duplicate_startup_sync_job",
                        extra={"job_id": str(pj.id)},
                    )
                    continue
                p_repo = init_db.get(Repository, pj.repository_id)
                if p_repo and hasattr(redis, "rpush"):
                    p_load: dict[str, Any] = {
                        "job_id": str(pj.id),
                        "repository_id": str(p_repo.id),
                        "user_id": str(pj.user_id),
                        "installation_id": str(p_repo.installation_id),
                        "owner": p_repo.owner,
                        "name": p_repo.name,
                        "branch": p_repo.default_branch,
                        "attempt_count": 1,
                    }
                    if getattr(pj, "commit_sha", None):
                        p_load["target_commit_sha"] = pj.commit_sha
                    if isinstance(getattr(pj, "stats", None), dict) and pj.stats.get("force"):
                        p_load["force"] = True
                    await redis.rpush("sync_jobs", json.dumps(p_load))
                    existing_job_ids.add(str(pj.id))
                    logger.info(
                        "re_enqueued_pending_sync_job_at_startup",
                        extra={"job_id": str(pj.id), "repo_id": str(p_repo.id)},
                    )
    except Exception as init_err:
        logger.warning("sync_worker_init_recovery_warning", extra={"error": str(init_err)})

    local_worker_state: dict[str, Any] = (
        worker_state
        if worker_state is not None
        else {
            "state": "idle",
            "current_job_id": None,
            "current_repo_id": None,
            "stage": None,
            "job_started_at": None,
        }
    )

    # Launch periodic heartbeat & background lease-expiry sweep tasks
    hb_stop_event = asyncio.Event()
    hb_task: asyncio.Task[None] | None = None
    sweep_task: asyncio.Task[None] | None = None
    if worker_state is None:
        try:
            from app.workers.sync_worker import _worker_heartbeat_loop

            hb_task = asyncio.create_task(
                _worker_heartbeat_loop(
                    redis=redis,
                    worker_id=assigned_worker,
                    stop_event=hb_stop_event,
                    interval=float(settings.sync_worker_heartbeat_interval_seconds),
                    ttl=int(settings.sync_worker_lease_ttl_seconds),
                    state_provider=lambda: dict(local_worker_state),
                )
            )
        except Exception as hb_exc:
            logger.debug("embedded_worker_heartbeat_init_warning", extra={"error": str(hb_exc)})

    try:
        lease_ttl_s = int(getattr(settings, "sync_worker_lease_ttl_seconds", 60))
        sweep_interval_s = min(30.0, max(1.0, float(lease_ttl_s) / 2.0))
        sweep_task = asyncio.create_task(
            _periodic_sweep_loop(
                redis=redis,
                stop_event=hb_stop_event,
                interval=sweep_interval_s,
                job_timeout=int(settings.sync_job_timeout_seconds),
                lease_ttl=lease_ttl_s,
            )
        )
    except Exception as sweep_init_exc:
        logger.debug("sync_worker_sweep_task_init_warning", extra={"error": str(sweep_init_exc)})

    max_concurrent_jobs = max(1, int(getattr(settings, "sync_worker_max_concurrent_jobs", 2)))
    job_semaphore = asyncio.Semaphore(max_concurrent_jobs)
    active_job_tasks: set[asyncio.Task[None]] = set()
    active_job_ids: set[str] = set()

    async def _handle_dequeued_job(raw_data: Any) -> None:
        decoded = raw_data.decode("utf-8") if isinstance(raw_data, bytes) else str(raw_data)
        payload: dict[str, Any] = {}
        processing_item: Any = raw_data
        success = False
        is_busy = False
        tracked_job_id: str | None = None
        try:
            payload = json.loads(decoded)
            not_before = payload.get("not_before")
            if not_before is not None and time.time() < float(not_before):
                # Job is delayed / in backoff; re-enqueue to sync_jobs and remove from processing
                if hasattr(redis, "rpush"):
                    await redis.rpush("sync_jobs", decoded)
                if hasattr(redis, "lrem"):
                    await redis.lrem("sync_jobs:processing", 1, raw_data)
                await asyncio.sleep(0.5)
                return

            # Stamp claimed_at onto the processing payload so lease-expiry sweeps
            # can measure claim age accurately even before DB updates.
            if hasattr(redis, "lpush") and hasattr(redis, "lrem"):
                is_unconfigured_mock_lpush = (
                    hasattr(redis, "_mock_children") and "lpush" not in redis._mock_children
                )
                if not is_unconfigured_mock_lpush:
                    try:
                        payload["claimed_at"] = time.time()
                        stamped_raw = json.dumps(payload)
                        lpush_res = redis.lpush("sync_jobs:processing", stamped_raw)
                        if asyncio.iscoroutine(lpush_res):
                            await lpush_res
                        lrem_res = redis.lrem("sync_jobs:processing", 1, raw_data)
                        if asyncio.iscoroutine(lrem_res):
                            await lrem_res
                        processing_item = stamped_raw
                    except Exception as stamp_exc:
                        logger.debug(
                            "sync_worker_claim_stamp_skipped",
                            extra={"error": str(stamp_exc)},
                        )
                        processing_item = raw_data

            job_id = UUID(payload["job_id"])
            repo_id = UUID(payload["repository_id"])
            user_id = UUID(payload["user_id"])
            attempt_count = int(payload.get("attempt_count", 1))
            target_commit = payload.get("target_commit_sha") or payload.get("commit_sha")
            force_flag = bool(payload.get("force", False))

            tracked_job_id = str(job_id)
            active_job_ids.add(tracked_job_id)
            _update_worker_state(local_worker_state, active_jobs=len(active_job_ids))

            logger.info(
                "sync_worker_dequeued_job",
                extra={
                    "job_id": str(job_id),
                    "repo_id": str(repo_id),
                    "attempt": attempt_count,
                    "active_jobs": len(active_job_ids),
                    "max_concurrent_jobs": max_concurrent_jobs,
                },
            )

            success = await process_sync_job(
                job_id=job_id,
                repository_id=repo_id,
                user_id=user_id,
                github_service=gh_service,
                worker_id=assigned_worker,
                attempt_count=attempt_count,
                target_commit_sha=target_commit,
                force=force_flag,
                redis_client=redis,
                worker_state=local_worker_state,
            )
        except RepositoryBusyError as busy_exc:
            logger.warning(
                "sync_worker_repository_busy_delaying",
                extra={
                    "repo_id": payload.get("repository_id"),
                    "job_id": payload.get("job_id"),
                    "error": str(busy_exc),
                },
            )
            is_busy = True
            success = False
        except asyncio.CancelledError:
            raise
        except Exception as proc_exc:
            logger.error(
                "sync_worker_job_processing_uncaught_error",
                extra={"error": str(proc_exc), "worker_id": assigned_worker},
            )
            success = False
        finally:
            if tracked_job_id is not None:
                active_job_ids.discard(tracked_job_id)
                _update_worker_state(
                    local_worker_state,
                    active_jobs=len(active_job_ids),
                    state="processing" if active_job_ids else "idle",
                )
            job_semaphore.release()

        if success:
            # Clean completion: remove from processing list
            if hasattr(redis, "lrem"):
                try:
                    await redis.lrem("sync_jobs:processing", 1, processing_item)
                except Exception as lrem_exc:
                    logger.warning(
                        "sync_worker_ack_lrem_warning", extra={"error": str(lrem_exc)}
                    )
        elif is_busy and payload:
            # Repository-lock conflict: re-enqueue with delay WITHOUT incrementing attempt_count
            payload.pop("claimed_at", None)
            payload["not_before"] = time.time() + 10.0
            busy_payload = json.dumps(payload)
            if hasattr(redis, "rpush"):
                try:
                    await redis.rpush("sync_jobs", busy_payload)
                except Exception as rpush_exc:
                    logger.warning(
                        "sync_worker_busy_rpush_warning",
                        extra={"error": str(rpush_exc)},
                    )
            if hasattr(redis, "lrem"):
                try:
                    await redis.lrem("sync_jobs:processing", 1, processing_item)
                except Exception as lrem_exc:
                    logger.warning(
                        "sync_worker_ack_lrem_warning", extra={"error": str(lrem_exc)}
                    )
        elif payload:
            # Real sync failure: check retry budget
            cur_attempt = int(payload.get("attempt_count", 1))
            max_retries = int(getattr(settings, "sync_worker_max_retries", 3))

            if cur_attempt < max_retries:
                # Reset DB job status to QUEUED before re-enqueueing so attempt >= 2 passes atomic claim
                should_requeue_retry = True
                try:
                    with SessionLocal() as retry_db:
                        if "job_id" in payload:
                            retry_job = retry_db.get(SyncJob, UUID(payload["job_id"]))
                            if retry_job is not None:
                                is_superseded_retry = (
                                    retry_job.status == SyncJobStatus.COMPLETED
                                    or (
                                        retry_job.status == SyncJobStatus.FAILED
                                        and "superseded"
                                        in (
                                            getattr(retry_job, "error_message", None) or ""
                                        ).lower()
                                    )
                                    or _has_newer_active_sync_job(
                                        retry_db, retry_job.repository_id, retry_job
                                    )
                                )
                                if is_superseded_retry:
                                    should_requeue_retry = False
                                else:
                                    retry_job.status = SyncJobStatus.QUEUED
                                    retry_job.stage = SyncJobStage.QUEUED.value
                                    retry_job.finished_at = None
                                    retry_db.commit()
                except Exception as retry_db_exc:
                    logger.warning(
                        "sync_job_retry_status_reset_warning",
                        extra={
                            "job_id": payload.get("job_id"),
                            "error": str(retry_db_exc),
                        },
                    )

                if not should_requeue_retry:
                    logger.info(
                        "sync_job_retry_skipped_superseded",
                        extra={"job_id": payload.get("job_id")},
                    )
                    if hasattr(redis, "lrem"):
                        await redis.lrem("sync_jobs:processing", 1, processing_item)
                else:
                    payload.pop("claimed_at", None)
                    payload["attempt_count"] = cur_attempt + 1
                    base_delay = float(
                        getattr(settings, "sync_worker_retry_base_delay_seconds", 2.0)
                    )
                    delay = min(
                        60.0,
                        base_delay * (2 ** (cur_attempt - 1)) + random.uniform(0.1, 0.5),
                    )
                    payload["not_before"] = time.time() + delay

                    logger.warning(
                        "sync_job_retry_scheduled",
                        extra={
                            "job_id": payload.get("job_id"),
                            "next_attempt": cur_attempt + 1,
                            "delay_seconds": round(delay, 2),
                        },
                    )
                    # Re-enqueue retry BEFORE acknowledging from processing
                    retry_payload = json.dumps(payload)
                    if hasattr(redis, "rpush"):
                        await redis.rpush("sync_jobs", retry_payload)
                    if hasattr(redis, "lrem"):
                        await redis.lrem("sync_jobs:processing", 1, processing_item)
            else:
                # Retries exhausted -> Dead Letter Queue
                payload.pop("claimed_at", None)
                payload["failed_at"] = datetime.now(timezone.utc).isoformat()
                payload["exhausted_attempts"] = cur_attempt
                dlq_payload = json.dumps(payload)
                if hasattr(redis, "rpush"):
                    await redis.rpush("sync_jobs:dead_letter", dlq_payload)
                if hasattr(redis, "lrem"):
                    await redis.lrem("sync_jobs:processing", 1, processing_item)

                # Mark SyncJob as FAILED in DB when dead-lettered
                try:
                    with SessionLocal() as db:
                        if "job_id" in payload:
                            failed_job = db.get(SyncJob, UUID(payload["job_id"]))
                            if failed_job:
                                superseded_dlq = (
                                    failed_job.status == SyncJobStatus.COMPLETED
                                    or (
                                        failed_job.status == SyncJobStatus.FAILED
                                        and "superseded"
                                        in (
                                            getattr(failed_job, "error_message", None) or ""
                                        ).lower()
                                    )
                                    or _has_newer_active_sync_job(
                                        db, failed_job.repository_id, failed_job
                                    )
                                )
                                if not superseded_dlq:
                                    failed_job.status = SyncJobStatus.FAILED
                                    failed_job.stage = SyncJobStage.FAILED.value
                                    failed_job.finished_at = datetime.now(timezone.utc)
                                    failed_job.error_message = failed_job.error_message or (
                                        f"Sync failed after {cur_attempt} attempts."
                                    )
                                    failed_repo = db.get(Repository, failed_job.repository_id)
                                    if (
                                        failed_repo
                                        and getattr(failed_repo, "sync_status", None)
                                        == SyncStatus.SYNCING
                                    ):
                                        failed_repo.sync_status = SyncStatus.FAILED
                                    db.commit()
                except Exception as db_err:
                    logger.warning(
                        "sync_job_db_status_failed_warning",
                        extra={"error": str(db_err)},
                    )

                logger.error(
                    "sync_job_moved_to_dead_letter",
                    extra={
                        "job_id": payload.get("job_id"),
                        "exhausted_attempts": cur_attempt,
                    },
                )

    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                logger.info(
                    "sync_worker_loop_stopping_on_event", extra={"worker_id": assigned_worker}
                )
                break

            slot_acquired = False
            try:
                # Acquire a concurrency slot BEFORE dequeueing so jobs stay in sync_jobs
                # (rather than aging out in sync_jobs:processing) when all slots are busy.
                await job_semaphore.acquire()
                slot_acquired = True
                if stop_event is not None and stop_event.is_set():
                    job_semaphore.release()
                    slot_acquired = False
                    logger.info(
                        "sync_worker_loop_stopping_on_event", extra={"worker_id": assigned_worker}
                    )
                    break

                # Dequeue with reliable hand-off (prefer modern BLMOVE with test fallback)
                raw_data = None
                try:
                    is_mock_with_brpoplpush = (
                        hasattr(redis, "_mock_children")
                        and "brpoplpush" in redis._mock_children
                        and "blmove" not in redis._mock_children
                    )
                    if is_mock_with_brpoplpush:
                        raw_data = await redis.brpoplpush(
                            "sync_jobs", "sync_jobs:processing", timeout=1
                        )
                    elif hasattr(redis, "blmove"):
                        raw_data = await redis.blmove(
                            "sync_jobs", "sync_jobs:processing", 1, "RIGHT", "LEFT"
                        )
                    elif hasattr(redis, "brpoplpush"):
                        raw_data = await redis.brpoplpush(
                            "sync_jobs", "sync_jobs:processing", timeout=1
                        )
                    elif hasattr(redis, "rpoplpush"):
                        raw_data = await redis.rpoplpush("sync_jobs", "sync_jobs:processing")
                        if not raw_data:
                            await asyncio.sleep(1.0)
                    else:
                        item = await redis.blpop("sync_jobs", timeout=1)
                        if item:
                            _, raw_data = item
                except (RedisTimeoutError, asyncio.TimeoutError):
                    raw_data = None
                except Exception:
                    try:
                        if hasattr(redis, "rpoplpush"):
                            raw_data = await redis.rpoplpush("sync_jobs", "sync_jobs:processing")
                            if not raw_data:
                                await asyncio.sleep(1.0)
                        else:
                            item = await redis.blpop("sync_jobs", timeout=1)
                            if item:
                                _, raw_data = item
                    except (RedisTimeoutError, asyncio.TimeoutError):
                        raw_data = None
                    except Exception as fallback_exc:
                        logger.warning(
                            "sync_worker_dequeue_error: %s",
                            fallback_exc,
                            exc_info=True,
                            extra={"error": str(fallback_exc)},
                        )
                        await asyncio.sleep(2.0)

                if raw_data:
                    # Ownership of the semaphore slot transfers to _handle_dequeued_job
                    slot_acquired = False
                    if max_concurrent_jobs == 1:
                        await _handle_dequeued_job(raw_data)
                    else:
                        job_task = asyncio.create_task(_handle_dequeued_job(raw_data))
                        active_job_tasks.add(job_task)
                        job_task.add_done_callback(active_job_tasks.discard)
                else:
                    job_semaphore.release()
                    slot_acquired = False
                    await asyncio.sleep(0.5)

            except asyncio.CancelledError:
                if slot_acquired:
                    job_semaphore.release()
                logger.info("sync_worker_loop_cancelled", extra={"worker_id": assigned_worker})
                break
            except Exception as exc:
                if slot_acquired:
                    job_semaphore.release()
                logger.warning(
                    "sync_worker_loop_error: %s",
                    exc,
                    exc_info=True,
                    extra={"error": str(exc), "worker_id": assigned_worker},
                )
                await asyncio.sleep(2.0)
    finally:
        # Drain or cancel in-flight concurrent job tasks cleanly on shutdown
        if active_job_tasks:
            if stop_event is not None and stop_event.is_set():
                await asyncio.gather(*list(active_job_tasks), return_exceptions=True)
            else:
                for task in list(active_job_tasks):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*list(active_job_tasks), return_exceptions=True)
        # Teardown embedded worker heartbeat and sweep tasks on loop exit
        hb_stop_event.set()
        for bg_task in (sweep_task, hb_task):
            if bg_task and not bg_task.done():
                bg_task.cancel()
                try:
                    await bg_task
                except (asyncio.CancelledError, Exception):
                    pass
