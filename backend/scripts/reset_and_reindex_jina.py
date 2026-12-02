"""Safe vector reset, selective Redis cache purge, Jina reindex enqueue, and verification CLI.

Implements Phase 7 of the Groq + Jina AI migration:
  1. Pre-flight check for paused indexing workers (aborts destructive reset if QUEUED/RUNNING jobs exist unless --force).
  2. Read-only pre-reset / post-reset DB inspection (defaults to --dry-run).
  3. Transactional PostgreSQL reset (--reset-db --confirm-destructive):
       - Deletes rows in ``code_chunks`` (and old vectors)
       - Nulls ``memory_entries.embedding`` ONLY (preserving memory text & metadata)
       - Resets ``repositories`` idempotency/commit/chunk markers (preserving repo registrations, users, GitHub installations)
  4. Selective Redis SCAN cleanup (--clear-redis --confirm-destructive):
       - Deletes ONLY embedding/retrieval keys (``emb:*``, ``retrieval:v1:*``,
         ``retrieval:v2:*``, ``retrieval:index_version:*``, ``lock:retrieval:*``,
         ``rate_limit:embeddings:gemini*``) — NEVER runs FLUSHDB / FLUSHALL.
  5. Enqueue forced full repository re-indexing (--enqueue-reindex) through RepositorySyncService.
  6. Post-rebuild verification (--verify) confirming 768 dimensions, ``jina-code-v1`` profile,
     ``jina-embeddings-v2-base-code`` model, zero legacy vectors, and query/doc parity.

Usage:
    PYTHONPATH=backend:. .venv/bin/python backend/scripts/reset_and_reindex_jina.py --dry-run
    PYTHONPATH=backend:. .venv/bin/python backend/scripts/reset_and_reindex_jina.py --reset-db --clear-redis --confirm-destructive
    PYTHONPATH=backend:. .venv/bin/python backend/scripts/reset_and_reindex_jina.py --enqueue-reindex --delay-seconds 1.0
    PYTHONPATH=backend:. .venv/bin/python backend/scripts/reset_and_reindex_jina.py --verify
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import sys
import time
from collections.abc import Callable, Iterable
from typing import Any
from uuid import UUID

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.core.errors import APIError
from app.core.redis import get_redis
from app.models.code_chunk import CodeChunk
from app.models.github_installation import GitHubInstallation
from app.models.memory_entry import MemoryEntry
from app.models.repository import Repository, SyncStatus
from app.models.sync_job import SyncJob, SyncJobStatus
from app.models.user import User
from app.repositories.repository_repository import RepositoryRepository
from app.services.repository_sync import RedisSyncJobQueue, RepositorySyncService, SyncJobQueue

logger = logging.getLogger(__name__)

TARGET_PROFILE_VERSION = "jina-code-v1"
TARGET_EMBEDDING_MODEL = "jina-embeddings-v2-base-code"
TARGET_DIMENSIONS = 768

EMBEDDING_REDIS_KEY_PATTERNS: tuple[str, ...] = (
    "emb:*",
    "retrieval:v1:*",
    "retrieval:v2:*",
    "retrieval:index_version:*",
    "lock:retrieval:*",
    "rate_limit:embeddings:gemini*",
)


def collect_db_inventory(db: Session) -> dict[str, Any]:
    """Collect read-only row counts and active sync job state for safe reporting."""
    active_jobs = int(
        db.scalar(
            select(func.count())
            .select_from(SyncJob)
            .where(SyncJob.status.in_([SyncJobStatus.QUEUED, SyncJobStatus.RUNNING]))
        )
        or 0
    )
    code_chunks_total = int(db.scalar(select(func.count()).select_from(CodeChunk)) or 0)
    memory_total = int(db.scalar(select(func.count()).select_from(MemoryEntry)) or 0)
    memory_with_embedding = int(
        db.scalar(
            select(func.count()).select_from(MemoryEntry).where(MemoryEntry.embedding.is_not(None))
        )
        or 0
    )
    repositories_total = int(db.scalar(select(func.count()).select_from(Repository)) or 0)
    repositories_synced = int(
        db.scalar(
            select(func.count())
            .select_from(Repository)
            .where(Repository.sync_status == SyncStatus.SYNCED)
        )
        or 0
    )
    repositories_not_synced = int(
        db.scalar(
            select(func.count())
            .select_from(Repository)
            .where(Repository.sync_status == SyncStatus.NOT_SYNCED)
        )
        or 0
    )
    users_total = int(db.scalar(select(func.count()).select_from(User)) or 0)
    installations_total = int(db.scalar(select(func.count()).select_from(GitHubInstallation)) or 0)

    return {
        "active_sync_jobs": active_jobs,
        "code_chunks_total": code_chunks_total,
        "memory_entries_total": memory_total,
        "memory_entries_with_embedding": memory_with_embedding,
        "repositories_total": repositories_total,
        "repositories_synced": repositories_synced,
        "repositories_not_synced": repositories_not_synced,
        "users_total": users_total,
        "github_installations_total": installations_total,
    }


def reset_database_embeddings(
    db: Session,
    *,
    confirm_destructive: bool,
    force: bool = False,
) -> dict[str, Any]:
    """Delete legacy code_chunks vectors, null memory_entries embeddings, and reset repo markers.

    Preserves repository registrations, GitHub installations, user data, and memory text/metadata.
    """
    if not confirm_destructive:
        raise ValueError(
            "Refusing destructive database reset without --confirm-destructive. "
            "Run with --dry-run first to inspect affected rows."
        )

    before = collect_db_inventory(db)
    if before["active_sync_jobs"] > 0 and not force:
        raise RuntimeError(
            f"Found {before['active_sync_jobs']} QUEUED/RUNNING sync jobs. "
            "Pause repository indexing workers before resetting embeddings, or pass --force."
        )

    deleted_chunks = int(db.query(CodeChunk).delete(synchronize_session=False) or 0)
    cleared_memories = int(
        db.execute(
            update(MemoryEntry).where(MemoryEntry.embedding.is_not(None)).values(embedding=None)
        ).rowcount
        or 0
    )
    reset_repos = int(
        db.execute(
            update(Repository).values(
                last_indexed_commit_sha=None,
                active_commit_sha=None,
                active_index_generation="gen_0",
                sync_status=SyncStatus.NOT_SYNCED,
                chunk_count=0,
                last_sync_error=None,
            )
        ).rowcount
        or 0
    )
    db.commit()

    after = collect_db_inventory(db)
    return {
        "status": "completed",
        "before": before,
        "after": after,
        "deleted_code_chunks": deleted_chunks,
        "cleared_memory_embeddings": cleared_memories,
        "reset_repositories": reset_repos,
    }


def scan_embedding_redis_keys(
    redis_client: Any,
    *,
    patterns: Iterable[str] = EMBEDDING_REDIS_KEY_PATTERNS,
    scan_count: int = 200,
) -> list[str]:
    """Find embedding and retrieval cache keys via SCAN without touching unrelated Redis keys."""
    found: list[str] = []
    seen: set[str] = set()
    for pattern in patterns:
        if hasattr(redis_client, "scan_iter"):
            iterator = redis_client.scan_iter(match=pattern, count=scan_count)
            for raw_key in iterator:
                key_str = raw_key.decode("utf-8") if isinstance(raw_key, bytes) else str(raw_key)
                if key_str not in seen:
                    seen.add(key_str)
                    found.append(key_str)
        elif hasattr(redis_client, "scan"):
            cursor: int | str = 0
            while True:
                cursor, batch = redis_client.scan(cursor=cursor, match=pattern, count=scan_count)
                for raw_key in batch:
                    key_str = (
                        raw_key.decode("utf-8") if isinstance(raw_key, bytes) else str(raw_key)
                    )
                    if key_str not in seen:
                        seen.add(key_str)
                        found.append(key_str)
                cursor_val = cursor.decode("utf-8") if isinstance(cursor, bytes) else str(cursor)
                if not cursor or cursor_val == "0":
                    break
        else:
            raise TypeError(
                "Redis client must support scan_iter() or scan() (never FLUSHDB/FLUSHALL)."
            )
    return found


def clear_embedding_redis_caches(
    redis_client: Any,
    *,
    confirm_destructive: bool,
    dry_run: bool = False,
    patterns: Iterable[str] = EMBEDDING_REDIS_KEY_PATTERNS,
) -> dict[str, Any]:
    """Delete ONLY embedding and retrieval cache keys via SCAN + batch DEL/UNLINK."""
    keys = scan_embedding_redis_keys(redis_client, patterns=patterns)
    if dry_run:
        return {
            "mode": "dry_run",
            "patterns": list(patterns),
            "matched_keys": len(keys),
            "deleted_keys": 0,
            "sample_keys": keys[:25],
        }
    if not confirm_destructive:
        raise ValueError("Refusing Redis cache deletion without --confirm-destructive.")

    deleted = 0
    chunk_size = 500
    for i in range(0, len(keys), chunk_size):
        batch = keys[i : i + chunk_size]
        if not batch:
            continue
        if hasattr(redis_client, "unlink"):
            deleted += int(redis_client.unlink(*batch) or 0)
        else:
            deleted += int(redis_client.delete(*batch) or 0)

    return {
        "mode": "executed",
        "patterns": list(patterns),
        "matched_keys": len(keys),
        "deleted_keys": deleted,
    }


def enqueue_full_jina_reindex(
    db: Session,
    *,
    queue: SyncJobQueue | None = None,
    redis_client: Any = None,
    repository_ids: list[UUID] | None = None,
    limit: int | None = None,
    delay_seconds: float = 0.5,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Enqueue forced full-rebuild sync jobs for repositories via RepositorySyncService."""
    if limit is not None and limit <= 0:
        raise ValueError("limit must be positive")
    if delay_seconds < 0:
        raise ValueError("delay_seconds must be non-negative")

    stmt = select(Repository).order_by(Repository.created_at.asc(), Repository.id.asc())
    if repository_ids:
        stmt = stmt.where(Repository.id.in_(repository_ids))
    if limit is not None:
        stmt = stmt.limit(limit)

    repos = list(db.scalars(stmt).all())
    active_queue = queue
    if active_queue is None:
        client = redis_client if redis_client is not None else get_redis()
        active_queue = RedisSyncJobQueue(client)

    repo_repo = RepositoryRepository(db)
    sync_service = RepositorySyncService(repo_repo, active_queue)

    enqueued: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for idx, repo in enumerate(repos):
        try:
            job = sync_service.request_sync(repo.id, repo.user_id, force=True)
            enqueued.append(
                {
                    "repository_id": str(repo.id),
                    "full_name": f"{repo.owner}/{repo.name}",
                    "job_id": str(job.id),
                }
            )
        except (APIError, SQLAlchemyError, RuntimeError, OSError) as exc:
            errors.append(
                {
                    "repository_id": str(repo.id),
                    "full_name": f"{repo.owner}/{repo.name}",
                    "error": str(exc),
                }
            )
            continue
        if delay_seconds > 0 and idx + 1 < len(repos):
            sleep_fn(delay_seconds)

    return {
        "repositories_targeted": len(repos),
        "enqueued_count": len(enqueued),
        "failed_count": len(errors),
        "enqueued_jobs": enqueued,
        "errors": errors,
    }


def _vector_len(vec: Any) -> int | None:
    if vec is None:
        return None
    if hasattr(vec, "__len__"):
        return len(vec)
    return None


def verify_jina_index_state(
    db: Session,
    *,
    live_embed_check: bool = False,
) -> dict[str, Any]:
    """Verify code_chunks, memory_entries, settings, and optional live Jina doc/query embeddings."""
    settings = get_settings()

    config_ok = (
        settings.ai_embedding_provider == "jina"
        and settings.jina_embedding_model == TARGET_EMBEDDING_MODEL
        and settings.embedding_dimensions == TARGET_DIMENSIONS
        and settings.embedding_profile_version == TARGET_PROFILE_VERSION
        and settings.embedding_document_task_type == "retrieval.passage"
        and settings.embedding_query_task_type == "retrieval.query"
    )

    chunks = list(db.scalars(select(CodeChunk)).all())
    legacy_profile_chunks = 0
    non_jina_model_chunks = 0
    bad_dimension_chunks = 0
    non_finite_chunks = 0

    for chunk in chunks:
        meta = chunk.chunk_metadata if isinstance(chunk.chunk_metadata, dict) else {}
        if meta.get("embedding_profile_version") != TARGET_PROFILE_VERSION:
            legacy_profile_chunks += 1
        if meta.get("embedding_model") != TARGET_EMBEDDING_MODEL:
            non_jina_model_chunks += 1
        vec = chunk.embedding
        vlen = _vector_len(vec)
        if vlen != TARGET_DIMENSIONS:
            bad_dimension_chunks += 1
        elif vec is not None:
            try:
                if any(not math.isfinite(float(x)) for x in vec):
                    non_finite_chunks += 1
            except (TypeError, ValueError):
                non_finite_chunks += 1

    memory_rows = list(
        db.scalars(select(MemoryEntry).where(MemoryEntry.embedding.is_not(None))).all()
    )
    bad_dimension_memories = sum(
        1 for m in memory_rows if _vector_len(m.embedding) != TARGET_DIMENSIONS
    )

    live_check_result: dict[str, Any] | None = None
    live_ok = True
    if live_embed_check:
        live_ok = False
        live_check_result = asyncio.run(_run_live_jina_parity_check(settings))
        live_ok = bool(live_check_result.get("passed"))

    db_ok = (
        legacy_profile_chunks == 0
        and non_jina_model_chunks == 0
        and bad_dimension_chunks == 0
        and non_finite_chunks == 0
        and bad_dimension_memories == 0
    )

    return {
        "passed": bool(config_ok and db_ok and live_ok),
        "config_ok": config_ok,
        "db_ok": db_ok,
        "expected": {
            "provider": "jina",
            "model": TARGET_EMBEDDING_MODEL,
            "dimensions": TARGET_DIMENSIONS,
            "profile_version": TARGET_PROFILE_VERSION,
        },
        "counts": {
            "total_code_chunks": len(chunks),
            "legacy_profile_chunks": legacy_profile_chunks,
            "non_jina_model_chunks": non_jina_model_chunks,
            "bad_dimension_chunks": bad_dimension_chunks,
            "non_finite_chunks": non_finite_chunks,
            "memory_entries_with_embedding": len(memory_rows),
            "bad_dimension_memories": bad_dimension_memories,
        },
        "live_embed_check": live_check_result,
    }


async def _run_live_jina_parity_check(settings: Any) -> dict[str, Any]:
    from ai.embeddings.factory import create_embedding_service

    service = create_embedding_service(settings=settings)
    try:
        doc_vecs = await service.embed_documents(["def verify_jina_embedding(): return 768"])
        query_vec = await service.embed_query("verify jina embedding")
        doc_vec = doc_vecs[0] if doc_vecs else []
        doc_norm = math.sqrt(sum(x * x for x in doc_vec)) if doc_vec else 0.0
        query_norm = math.sqrt(sum(x * x for x in query_vec)) if query_vec else 0.0
        passed = (
            len(doc_vec) == TARGET_DIMENSIONS
            and len(query_vec) == TARGET_DIMENSIONS
            and abs(doc_norm - 1.0) < 1e-3
            and abs(query_norm - 1.0) < 1e-3
            and service.provider.model_name == TARGET_EMBEDDING_MODEL
            and service.profile_version == TARGET_PROFILE_VERSION
        )
        return {
            "passed": passed,
            "provider": service.provider.provider_name,
            "model": service.provider.model_name,
            "profile_version": service.profile_version,
            "doc_dimensions": len(doc_vec),
            "query_dimensions": len(query_vec),
            "doc_l2_norm": round(doc_norm, 6),
            "query_l2_norm": round(query_norm, 6),
        }
    finally:
        await service.aclose()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Safely reset legacy Gemini embeddings, clear Redis embedding caches, enqueue Jina reindex, and verify 768-dim Jina state."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Read-only pre-flight inspection of DB counts and Redis cache keys (default if no action selected).",
    )
    parser.add_argument(
        "--reset-db",
        action="store_true",
        default=False,
        help="Delete code_chunks, clear memory_entries.embedding, and reset repository sync/commit markers (requires --confirm-destructive).",
    )
    parser.add_argument(
        "--clear-redis",
        action="store_true",
        default=False,
        help="SCAN-delete embedding & retrieval Redis keys only (requires --confirm-destructive).",
    )
    parser.add_argument(
        "--enqueue-reindex",
        action="store_true",
        default=False,
        help="Enqueue forced full repository re-indexing jobs through RepositorySyncService.",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        default=False,
        help="Verify active 768-dim Jina configuration and absence of legacy vectors.",
    )
    parser.add_argument(
        "--live-embed-check",
        action="store_true",
        default=False,
        help="Used with --verify: call Jina API for 1 document + 1 query embedding and assert 768-dim parity.",
    )
    parser.add_argument(
        "--confirm-destructive",
        action="store_true",
        default=False,
        help="Explicit safeguard required for --reset-db and --clear-redis.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Proceed with --reset-db even if QUEUED/RUNNING sync_jobs exist.",
    )
    parser.add_argument(
        "--repository-id",
        action="append",
        default=None,
        help="Optional repository UUID filter for --enqueue-reindex (repeatable).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum repositories to enqueue during --enqueue-reindex.",
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=0.5,
        help="Delay in seconds between enqueued reindex jobs (default: 0.5).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    explicit_action = any([args.reset_db, args.clear_redis, args.enqueue_reindex, args.verify])
    dry_run = bool(args.dry_run) or not explicit_action

    summary: dict[str, Any] = {}
    exit_code = 0

    with SessionLocal() as db:
        if dry_run:
            db_info = collect_db_inventory(db)
            redis_info: dict[str, Any]
            try:
                redis_client = get_redis()
                redis_info = clear_embedding_redis_caches(
                    redis_client, confirm_destructive=False, dry_run=True
                )
            except Exception as exc:  # noqa: BLE001
                redis_info = {"error": str(exc)}
            summary["dry_run"] = {"database": db_info, "redis": redis_info}

        if args.reset_db:
            summary["reset_db"] = reset_database_embeddings(
                db,
                confirm_destructive=bool(args.confirm_destructive),
                force=bool(args.force),
            )

        if args.clear_redis:
            redis_client = get_redis()
            summary["clear_redis"] = clear_embedding_redis_caches(
                redis_client,
                confirm_destructive=bool(args.confirm_destructive),
                dry_run=False,
            )

        if args.enqueue_reindex:
            repo_uuids = [UUID(rid) for rid in args.repository_id] if args.repository_id else None
            summary["enqueue_reindex"] = enqueue_full_jina_reindex(
                db,
                repository_ids=repo_uuids,
                limit=args.limit,
                delay_seconds=args.delay_seconds,
            )
            if summary["enqueue_reindex"].get("failed_count", 0) > 0:
                exit_code = 1

        if args.verify:
            summary["verify"] = verify_jina_index_state(
                db, live_embed_check=bool(args.live_embed_check)
            )
            if not summary["verify"].get("passed"):
                exit_code = 1

    print(json.dumps(summary, indent=2, default=str))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
