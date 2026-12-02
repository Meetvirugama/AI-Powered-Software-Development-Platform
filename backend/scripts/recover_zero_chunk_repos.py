"""Detect and recover SYNCED repositories that have files but 0 persisted code chunks (SYNC-003).

Defaults strictly to read-only ``--dry-run`` mode. Pass ``--execute`` explicitly to refresh
denormalized counts and enqueue bounded-rate ``force=True`` re-index jobs through
``RepositorySyncService``. Never deletes repository metadata or user data.

Usage:
    PYTHONPATH=backend:. .venv/bin/python backend/scripts/recover_zero_chunk_repos.py --dry-run
    PYTHONPATH=backend:. .venv/bin/python backend/scripts/recover_zero_chunk_repos.py --execute --limit 10 --delay-seconds 2.0
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from collections.abc import Callable
from typing import Any
from uuid import UUID

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.core.database import SessionLocal
from app.core.errors import APIError
from app.core.redis import get_redis
from app.models.repository import SyncStatus
from app.repositories.repository_repository import (
    RepositoryRepository,
    detect_zero_chunk_synced_repositories,
)
from app.services.repository_sync import RedisSyncJobQueue, RepositorySyncService, SyncJobQueue
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

# Canonical read-only SQL corresponding to detect_zero_chunk_synced_repositories().
ZERO_CHUNK_SYNCED_REPOS_SQL = """
SELECT
    r.id AS repository_id,
    r.user_id,
    r.owner,
    r.name,
    r.sync_status,
    r.file_count AS stored_file_count,
    r.chunk_count AS stored_chunk_count,
    COUNT(DISTINCT rf.id) AS actual_file_count,
    COUNT(cc.id) AS actual_chunk_count,
    r.last_indexed_commit_sha,
    r.last_synced_at
FROM repositories r
JOIN repository_files rf ON rf.repository_id = r.id AND COALESCE(rf.size_bytes, 0) > 0
LEFT JOIN code_chunks cc ON cc.repository_id = r.id
WHERE r.sync_status = 'SYNCED'
GROUP BY r.id
HAVING COUNT(DISTINCT rf.id) > 0 AND COUNT(cc.id) = 0
ORDER BY r.created_at ASC, r.id ASC;
""".strip()


def run_recovery(
    db: Session,
    *,
    execute: bool = False,
    limit: int | None = None,
    delay_seconds: float = 1.0,
    queue: SyncJobQueue | None = None,
    redis_client: Any = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Detect zero-chunk SYNCED repositories and optionally enqueue forced re-sync jobs."""
    if limit is not None and limit <= 0:
        raise ValueError("limit must be a positive integer")
    if delay_seconds < 0:
        raise ValueError("delay_seconds must be non-negative")

    candidates = detect_zero_chunk_synced_repositories(db, limit=limit)

    if not execute:
        return {
            "mode": "dry_run",
            "candidates_found": len(candidates),
            "enqueued_count": 0,
            "skipped_count": 0,
            "failed_count": 0,
            "candidates": [
                {
                    **item,
                    "repository_id": str(item["repository_id"]),
                    "user_id": str(item["user_id"]),
                }
                for item in candidates
            ],
            "enqueued_jobs": [],
        }

    active_queue = queue
    if active_queue is None:
        client = redis_client if redis_client is not None else get_redis()
        active_queue = RedisSyncJobQueue(client)

    repo_repo = RepositoryRepository(db)
    sync_service = RepositorySyncService(repo_repo, active_queue)

    enqueued_jobs: list[dict[str, Any]] = []
    skipped_repositories: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for idx, candidate in enumerate(candidates):
        raw_repo_id = candidate["repository_id"]
        repo_id = raw_repo_id if isinstance(raw_repo_id, UUID) else UUID(str(raw_repo_id))

        # Refresh counts from live database rows before deciding to enqueue.
        live_files, live_symbols, live_chunks = repo_repo.refresh_repository_counts(repo_id)
        db.commit()

        repo = repo_repo.get_by_id(repo_id)
        if (
            repo is None
            or repo.sync_status != SyncStatus.SYNCED
            or live_files <= 0
            or live_chunks > 0
        ):
            reason = (
                "repository_missing"
                if repo is None
                else (
                    "chunks_already_present"
                    if live_chunks > 0
                    else (
                        "no_files_remaining"
                        if live_files <= 0
                        else f"status_changed_to_{getattr(repo.sync_status, 'value', repo.sync_status)}"
                    )
                )
            )
            skipped_repositories.append(
                {
                    "repository_id": str(repo_id),
                    "reason": reason,
                    "live_file_count": live_files,
                    "live_symbol_count": live_symbols,
                    "live_chunk_count": live_chunks,
                }
            )
            continue

        try:
            job = sync_service.request_sync(repo.id, repo.user_id, force=True)
        except (APIError, SQLAlchemyError, RuntimeError, OSError) as exc:
            logger.error(
                "zero_chunk_recovery_enqueue_failed",
                extra={"repository_id": str(repo_id), "error": str(exc)},
            )
            errors.append({"repository_id": str(repo_id), "error": str(exc)})
            continue

        enqueued_jobs.append(
            {
                "repository_id": str(repo.id),
                "full_name": f"{repo.owner}/{repo.name}",
                "job_id": str(job.id),
                "live_file_count": live_files,
                "live_chunk_count": live_chunks,
            }
        )

        if delay_seconds > 0 and idx + 1 < len(candidates):
            sleep_fn(delay_seconds)

    return {
        "mode": "execute",
        "candidates_found": len(candidates),
        "enqueued_count": len(enqueued_jobs),
        "skipped_count": len(skipped_repositories),
        "failed_count": len(errors),
        "candidates": [
            {
                **item,
                "repository_id": str(item["repository_id"]),
                "user_id": str(item["user_id"]),
            }
            for item in candidates
        ],
        "enqueued_jobs": enqueued_jobs,
        "skipped_repositories": skipped_repositories,
        "errors": errors,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Detect and recover SYNCED repositories with 0 persisted code chunks."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Read-only detection only (default).",
    )
    mode_group.add_argument(
        "--execute",
        action="store_true",
        default=False,
        help="Refresh counts and enqueue force=True re-index jobs.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of repositories to inspect/enqueue.",
    )
    parser.add_argument(
        "--delay-seconds",
        type=float,
        default=1.0,
        help="Delay in seconds between enqueued jobs (default: 1.0).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    execute = bool(args.execute) and not bool(args.dry_run)

    with SessionLocal() as db:
        summary = run_recovery(
            db,
            execute=execute,
            limit=args.limit,
            delay_seconds=args.delay_seconds,
        )

    print(json.dumps(summary, indent=2, default=str))
    return 1 if summary.get("failed_count", 0) > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
