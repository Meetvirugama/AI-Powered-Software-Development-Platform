import logging
import os
import shutil
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session, load_only

from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.models.code_symbol import CodeSymbol
from app.models.sync_job import SYNC_ERROR_MAX_CHARS, SyncJob, SyncJobStage, SyncJobStatus

logger = logging.getLogger(__name__)

REPO_DELETED_TOMBSTONE_PREFIX = "repo:deleted:"
REPO_DELETED_TOMBSTONE_TTL_SECONDS = 3600


def _resolve_sync_redis(redis_client: Any = None) -> Any:
    if redis_client is not None:
        return redis_client
    try:
        from app.core.redis import get_redis

        return get_redis()
    except Exception:
        return None


def mark_repository_deleted_tombstone(
    repo_id: uuid.UUID,
    redis_client: Any = None,
    ttl_seconds: int = REPO_DELETED_TOMBSTONE_TTL_SECONDS,
) -> None:
    """Set a short-lived Redis tombstone so in-flight workers abort before committing stale chunks."""
    client = _resolve_sync_redis(redis_client)
    if client is None or not hasattr(client, "set"):
        return
    try:
        client.set(f"{REPO_DELETED_TOMBSTONE_PREFIX}{repo_id}", "1", ex=ttl_seconds)
    except Exception as exc:
        logger.debug("repo_deleted_tombstone_set_skipped", extra={"repo_id": str(repo_id), "error": str(exc)})


def clear_repository_deleted_tombstone(
    repo_id: uuid.UUID,
    redis_client: Any = None,
) -> None:
    """Clear the deletion tombstone (used if the DB deletion transaction rolls back)."""
    client = _resolve_sync_redis(redis_client)
    if client is None or not hasattr(client, "delete"):
        return
    try:
        client.delete(f"{REPO_DELETED_TOMBSTONE_PREFIX}{repo_id}")
    except Exception as exc:
        logger.debug("repo_deleted_tombstone_clear_skipped", extra={"repo_id": str(repo_id), "error": str(exc)})


def is_repository_deleted_tombstone(
    repo_id: uuid.UUID,
    redis_client: Any = None,
) -> bool:
    """Return True when a Redis deletion tombstone is present for repo_id."""
    client = _resolve_sync_redis(redis_client)
    if client is None or not hasattr(client, "exists"):
        return False
    try:
        val = client.exists(f"{REPO_DELETED_TOMBSTONE_PREFIX}{repo_id}")
        return isinstance(val, (int, bool)) and not isinstance(val, bool) and val > 0 or val is True
    except Exception:
        return False


async def is_repository_deleted_tombstone_async(
    repo_id: uuid.UUID,
    redis_client: Any = None,
) -> bool:
    """Async check for whether repo_id has an active Redis deletion tombstone."""
    import inspect

    client = redis_client
    if client is None:
        try:
            from app.core.redis import get_redis_async

            client = await get_redis_async()
        except Exception:
            client = None
    if client is None or not hasattr(client, "exists"):
        return False
    try:
        res = client.exists(f"{REPO_DELETED_TOMBSTONE_PREFIX}{repo_id}")
        if inspect.isawaitable(res):
            res = await res
        if isinstance(res, bool):
            return res
        return isinstance(res, int) and res > 0
    except Exception:
        return False


def purge_repository_indexing_data(
    session: Session,
    repo_id: uuid.UUID,
    *,
    include_memories: bool = False,
) -> dict[str, int]:
    """Delete vector chunks, symbols, graph edges, and indexed files for repo_id inside the caller's transaction.

    Verifies fail-closed that zero CodeChunk (and MemoryEntry when include_memories=True) rows remain.
    """
    from sqlalchemy import delete, update

    from app.models.code_chunk import CodeChunk
    from app.models.code_symbol import CodeSymbol
    from app.models.memory_entry import MemoryEntry
    from app.models.repository_file import RepositoryFile
    from app.models.symbol_edge import SymbolEdge

    def _rowcount(res: Any) -> int:
        rc = getattr(res, "rowcount", 0)
        return rc if isinstance(rc, int) and not isinstance(rc, bool) and rc >= 0 else 0

    chunk_res = session.execute(delete(CodeChunk).where(CodeChunk.repository_id == repo_id))
    edge_res = session.execute(delete(SymbolEdge).where(SymbolEdge.repository_id == repo_id))
    session.execute(
        update(CodeSymbol)
        .where(CodeSymbol.repository_id == repo_id, CodeSymbol.parent_id.isnot(None))
        .values(parent_id=None)
    )
    sym_res = session.execute(delete(CodeSymbol).where(CodeSymbol.repository_id == repo_id))
    file_res = session.execute(delete(RepositoryFile).where(RepositoryFile.repository_id == repo_id))

    mem_deleted = 0
    if include_memories:
        mem_res = session.execute(delete(MemoryEntry).where(MemoryEntry.repository_id == repo_id))
        mem_deleted = _rowcount(mem_res)

    session.flush()

    remaining_chunks = session.scalar(
        select(func.count(CodeChunk.id)).where(CodeChunk.repository_id == repo_id)
    )
    if isinstance(remaining_chunks, int) and not isinstance(remaining_chunks, bool) and remaining_chunks > 0:
        raise RuntimeError(
            f"Vector purge verification failed: {remaining_chunks} code_chunks still remain for repository {repo_id}"
        )

    if include_memories:
        remaining_memories = session.scalar(
            select(func.count(MemoryEntry.id)).where(MemoryEntry.repository_id == repo_id)
        )
        if isinstance(remaining_memories, int) and not isinstance(remaining_memories, bool) and remaining_memories > 0:
            raise RuntimeError(
                f"Vector purge verification failed: {remaining_memories} memory_entries still remain for repository {repo_id}"
            )

    return {
        "code_chunks": _rowcount(chunk_res),
        "symbol_edges": _rowcount(edge_res),
        "code_symbols": _rowcount(sym_res),
        "repository_files": _rowcount(file_res),
        "memory_entries": mem_deleted,
    }


def normalize_repo_path(path: str) -> str:
    """Strip whitespace and leading "./" / "/" prefixes without eating dot-files.

    ``str.lstrip("./")`` removes *characters*, so ".github/ci.yml" became "github/ci.yml".
    """
    clean = (path or "").strip().replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    return clean.lstrip("/")


def _escape_like(value: str) -> str:
    """Escape LIKE wildcards so "_" and "%" in file paths match literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class RepositoryRepository:
    def __init__(self, session: Session):
        self.session = session

    def create(self, user_id: uuid.UUID, installation_id: uuid.UUID, github_repo_id: str, owner: str, name: str, default_branch: str, language: Optional[str] = None) -> Repository:
        repo = Repository(
            user_id=user_id,
            installation_id=installation_id,
            github_repo_id=github_repo_id,
            owner=owner,
            name=name,
            default_branch=default_branch,
            language=language
        )
        self.session.add(repo)
        self.session.commit()
        self.session.refresh(repo)
        return repo

    def get_by_id(self, repo_id: uuid.UUID) -> Optional[Repository]:
        return self.session.get(Repository, repo_id)

    def get_for_user(self, repo_id: uuid.UUID, user_id: uuid.UUID) -> Optional[Repository]:
        stmt = select(Repository).where(Repository.id == repo_id, Repository.user_id == user_id)
        return self.session.execute(stmt).scalar_one_or_none()

    def get_by_github_id_and_user(self, github_repo_id: str, user_id: uuid.UUID) -> Optional[Repository]:
        stmt = select(Repository).where(
            Repository.github_repo_id == github_repo_id,
            Repository.user_id == user_id,
        )
        return self.session.execute(stmt).scalar_one_or_none()

    def list_by_user(
        self,
        user_id: uuid.UUID,
        skip: int = 0,
        limit: Optional[int] = None,
    ) -> List[Repository]:
        stmt = (
            select(Repository)
            .where(Repository.user_id == user_id)
            .order_by(Repository.created_at.desc(), Repository.id.desc())
        )
        if skip:
            stmt = stmt.offset(skip)
        if limit is not None:
            stmt = stmt.limit(limit)
        return list(self.session.scalars(stmt).all())

    def update_sync_status(self, repo_id: uuid.UUID, status: SyncStatus) -> Optional[Repository]:
        repo = self.get_by_id(repo_id)
        if repo:
            repo.sync_status = status
            self.session.commit()
            self.session.refresh(repo)
        return repo

    def list_files(
        self, repo_id: uuid.UUID, offset: int, limit: int, path: Optional[str] = None
    ) -> tuple[list[RepositoryFile], int]:
        statement = select(RepositoryFile).where(RepositoryFile.repository_id == repo_id)
        if path:
            clean_path = normalize_repo_path(path)
            if clean_path:
                statement = statement.where(
                    RepositoryFile.path.ilike(f"%{_escape_like(clean_path)}%", escape="\\")
                )
        total = self.session.scalar(select(func.count()).select_from(statement.subquery())) or 0
        statement = statement.order_by(RepositoryFile.path).offset(offset).limit(limit).options(load_only(
            RepositoryFile.id, RepositoryFile.path, RepositoryFile.language,
            RepositoryFile.size_bytes, RepositoryFile.line_count, RepositoryFile.content_hash,
            RepositoryFile.last_indexed_at,
        ))
        return list(self.session.scalars(statement).all()), total

    def get_file_by_path(self, repo_id: uuid.UUID, path: str) -> Optional[RepositoryFile]:
        clean_path = normalize_repo_path(path)
        statement = select(RepositoryFile).where(
            RepositoryFile.repository_id == repo_id,
            RepositoryFile.path == clean_path,
        )
        return self.session.scalars(statement).first()

    def count_by_user(self, user_id: uuid.UUID) -> int:
        stmt = select(func.count(Repository.id)).where(Repository.user_id == user_id)
        return int(self.session.scalar(stmt) or 0)

    def list_symbols(
        self,
        repo_id: uuid.UUID,
        offset: int,
        limit: int,
        *,
        kind: Optional[str] = None,
        file_id: Optional[uuid.UUID] = None,
        query: Optional[str] = None,
    ) -> tuple[list[CodeSymbol], int]:
        statement = select(CodeSymbol).where(CodeSymbol.repository_id == repo_id)
        if kind:
            statement = statement.where(CodeSymbol.kind == kind)
        if file_id:
            statement = statement.where(CodeSymbol.file_id == file_id)
        if query and query.strip():
            statement = statement.where(
                CodeSymbol.name.ilike(f"%{_escape_like(query.strip())}%", escape="\\")
            )
        total = self.session.scalar(select(func.count()).select_from(statement.subquery())) or 0
        statement = statement.order_by(CodeSymbol.name, CodeSymbol.start_line).offset(offset).limit(limit).options(
            load_only(
                CodeSymbol.id, CodeSymbol.file_id, CodeSymbol.name, CodeSymbol.kind, CodeSymbol.start_line,
                CodeSymbol.end_line, CodeSymbol.signature, CodeSymbol.parent_id, CodeSymbol.importance_score,
            )
        )
        return list(self.session.scalars(statement).all()), total

    def create_sync_job(self, repository_id: uuid.UUID, user_id: uuid.UUID) -> SyncJob:
        job = SyncJob(repository_id=repository_id, user_id=user_id, status=SyncJobStatus.QUEUED)
        self.session.add(job)
        self.session.commit()
        self.session.refresh(job)
        return job

    def create_sync_job_and_mark_syncing(
        self,
        repository_id: uuid.UUID,
        user_id: uuid.UUID,
        *,
        commit_sha: Optional[str] = None,
        force: bool = False,
    ) -> SyncJob:
        """Atomically create a QUEUED SyncJob and mark the repository SYNCING in one transaction (SYNC-008)."""
        job = SyncJob(
            repository_id=repository_id,
            user_id=user_id,
            status=SyncJobStatus.QUEUED,
            stage=SyncJobStage.QUEUED.value,
            commit_sha=commit_sha,
            stats={"force": True} if force else None,
        )
        try:
            self.session.add(job)
            repo = self.get_by_id(repository_id)
            if repo is not None:
                repo.sync_status = SyncStatus.SYNCING
            self.session.commit()
            self.session.refresh(job)
            return job
        except Exception:
            self.session.rollback()
            raise

    def mark_sync_job_failed(self, job_id: uuid.UUID, error_message: Optional[str] = None) -> Optional[SyncJob]:
        """Record a dispatch failure after a job has been persisted."""
        job = self.session.get(SyncJob, job_id)
        if job:
            job.status = SyncJobStatus.FAILED
            job.stage = SyncJobStage.FAILED.value
            job.finished_at = datetime.now(timezone.utc)
            if error_message:
                job.error_message = error_message[:SYNC_ERROR_MAX_CHARS]
            repo = self.get_by_id(job.repository_id)
            if repo is not None:
                repo.last_sync_error = job.error_message
            self.session.commit()
            self.session.refresh(job)
        return job

    def count_persisted_chunks(self, repository_id: uuid.UUID) -> int:
        """Return live persisted CodeChunk count for a repository."""
        from app.models.code_chunk import CodeChunk

        return int(
            self.session.scalar(
                select(func.count(CodeChunk.id)).where(CodeChunk.repository_id == repository_id)
            )
            or 0
        )

    def refresh_repository_counts(
        self, repository_id: uuid.UUID, *, commit: bool = False
    ) -> tuple[int, int, int]:
        """Recompute and persist denormalized file, symbol, and chunk counts for one repository."""
        from app.models.code_chunk import CodeChunk

        file_count = int(
            self.session.scalar(
                select(func.count(RepositoryFile.id)).where(RepositoryFile.repository_id == repository_id)
            )
            or 0
        )
        symbol_count = int(
            self.session.scalar(
                select(func.count(CodeSymbol.id)).where(CodeSymbol.repository_id == repository_id)
            )
            or 0
        )
        chunk_count = int(
            self.session.scalar(
                select(func.count(CodeChunk.id)).where(CodeChunk.repository_id == repository_id)
            )
            or 0
        )
        repo = self.get_by_id(repository_id)
        if repo is not None:
            repo.file_count = file_count
            repo.symbol_count = symbol_count
            repo.chunk_count = chunk_count
        if commit:
            self.session.commit()
        return file_count, symbol_count, chunk_count

    def detect_zero_chunk_synced_repositories(
        self, *, limit: Optional[int] = None
    ) -> list[dict[str, Any]]:
        """Read-only helper returning SYNCED repositories with files but 0 persisted code_chunks."""
        return detect_zero_chunk_synced_repositories(self.session, limit=limit)

    def list_sync_jobs(self, repository_id: uuid.UUID, limit: int = 20) -> list[SyncJob]:
        stmt = (
            select(SyncJob)
            .where(SyncJob.repository_id == repository_id)
            .order_by(SyncJob.created_at.desc())
            .limit(limit)
        )
        return list(self.session.scalars(stmt).all())

    def get_sync_job(self, repository_id: uuid.UUID, job_id: uuid.UUID) -> Optional[SyncJob]:
        stmt = select(SyncJob).where(SyncJob.id == job_id, SyncJob.repository_id == repository_id)
        return self.session.scalars(stmt).first()

    def latest_sync_errors(self, repository_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
        """Error message of the most recent job per repository, only when that job FAILED."""
        if not repository_ids:
            return {}
        ranked = (
            select(
                SyncJob.repository_id.label("repository_id"),
                SyncJob.status.label("status"),
                SyncJob.error_message.label("error_message"),
                func.row_number()
                .over(
                    partition_by=SyncJob.repository_id,
                    order_by=(SyncJob.created_at.desc(), SyncJob.id.desc()),
                )
                .label("rn"),
            )
            .where(SyncJob.repository_id.in_(repository_ids))
            .subquery()
        )
        stmt = select(ranked.c.repository_id, ranked.c.status, ranked.c.error_message).where(ranked.c.rn == 1)
        latest: dict[uuid.UUID, str] = {}
        for repo_id, status, error in self.session.execute(stmt).all():
            if status == SyncJobStatus.FAILED:
                latest[repo_id] = error or "Synchronization failed."
        return latest

    def get_active_sync_job(self, repository_id: uuid.UUID) -> Optional[SyncJob]:
        """Find the most recent in-flight (QUEUED or RUNNING) sync job for a repository."""
        if not hasattr(self.session, "scalars"):
            return None
        stmt = (
            select(SyncJob)
            .where(
                SyncJob.repository_id == repository_id,
                SyncJob.status.in_([SyncJobStatus.QUEUED, SyncJobStatus.RUNNING]),
            )
            .order_by(SyncJob.created_at.desc())
        )
        return self.session.scalars(stmt).first()

    def get_stale_sync_jobs(self, timeout_seconds: int = 600) -> list[SyncJob]:
        """Retrieve all QUEUED or RUNNING sync jobs exceeding timeout threshold."""
        if not hasattr(self.session, "scalars"):
            return []
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=timeout_seconds)
        stmt = (
            select(SyncJob)
            .where(
                SyncJob.status.in_([SyncJobStatus.QUEUED, SyncJobStatus.RUNNING]),
                func.coalesce(SyncJob.updated_at, SyncJob.created_at) < cutoff,
            )
            .order_by(SyncJob.created_at.asc())
        )
        return list(self.session.scalars(stmt).all())

    def delete(self, repo_id: uuid.UUID, redis_client: Any = None) -> bool:
        """Atomically delete a repository and all related dependent records without swallowing errors.

        Sets a Redis deletion tombstone before DB work so active sync workers abort cleanly,
        deletes all relational and pgvector records atomically, and cleans up external
        filesystem/Redis/in-memory resources post-commit.
        """
        repo = self.get_by_id(repo_id)
        if not repo:
            return False

        from sqlalchemy import delete, update

        from app.models.analysis_finding import AnalysisFinding
        from app.models.analysis_run import AnalysisRun
        from app.models.chat_conversation import ChatConversation, ChatMessageRecord
        from app.models.pull_request import PullRequest
        from app.models.sync_job import SyncJob
        from app.models.task import GitHubIssue, Task
        from app.models.webhook_event import GitHubWebhookEvent

        # Signal in-flight workers/indexers before deleting so they abort before persisting new chunks
        mark_repository_deleted_tombstone(repo_id, redis_client=redis_client)

        workspace_paths: list[str] = []
        try:
            # Audit log events are explicitly retained with repository_id set to NULL
            self.session.execute(
                update(GitHubWebhookEvent)
                .where(GitHubWebhookEvent.repository_id == repo_id)
                .values(repository_id=None)
            )

            # Pre-collect task workspace directories to clean up post-commit
            tasks = list(self.session.scalars(select(Task).where(Task.repository_id == repo_id)).all())
            for task_obj in tasks:
                workspace_paths.append(f".workspaces/task-{task_obj.id}")
                self.session.delete(task_obj)
            self.session.flush()

            conv_ids_subq = select(ChatConversation.id).where(ChatConversation.repository_id == repo_id)
            self.session.execute(
                delete(ChatMessageRecord).where(ChatMessageRecord.conversation_id.in_(conv_ids_subq))
            )
            self.session.execute(delete(ChatConversation).where(ChatConversation.repository_id == repo_id))

            self.session.execute(delete(GitHubIssue).where(GitHubIssue.repository_id == repo_id))
            self.session.execute(delete(AnalysisFinding).where(AnalysisFinding.repository_id == repo_id))
            self.session.execute(delete(AnalysisRun).where(AnalysisRun.repository_id == repo_id))
            self.session.execute(delete(PullRequest).where(PullRequest.repository_id == repo_id))

            purge_repository_indexing_data(self.session, repo_id, include_memories=True)

            self.session.execute(delete(SyncJob).where(SyncJob.repository_id == repo_id))
            self.session.delete(repo)
            self.session.commit()
        except Exception as exc:
            self.session.rollback()
            clear_repository_deleted_tombstone(repo_id, redis_client=redis_client)
            logger.error("repository_deletion_failed", extra={"repo_id": str(repo_id), "error": str(exc)})
            raise

        # Post-commit: Clean up external filesystem resources (Issue #183)
        try:
            cleanup_repository_filesystem_resources(repo_id, workspace_paths)
        except Exception as fs_exc:
            logger.warning("post_delete_filesystem_cleanup_warning", extra={"error": str(fs_exc), "repo_id": str(repo_id)})

        # Post-commit: Clean up Redis cache keys and job queue references (Issue #183)
        try:
            cleanup_repository_redis_resources(repo_id, redis_client)
        except Exception as redis_exc:
            logger.warning("post_delete_redis_cleanup_warning", extra={"error": str(redis_exc), "repo_id": str(repo_id)})

        return True


def cleanup_repository_filesystem_resources(
    repo_id: uuid.UUID,
    workspace_paths: list[str] | None = None,
) -> dict[str, int]:
    """Clean up filesystem workspaces, snapshots, and temporary clones for a deleted repository."""
    removed = {"intelligence_snapshots": 0, "clones": 0, "task_workspaces": 0}

    # 1. Clean repository intelligence snapshots: .workspaces/repository-intelligence/{repo_id}
    try:
        raw_intel_base = os.getenv("REPOSITORY_INTELLIGENCE_DIR", ".workspaces/repository-intelligence")
        base_intel = Path(raw_intel_base).resolve()
        repo_intel_dir = (base_intel / str(repo_id)).resolve()
        if (
            repo_intel_dir.is_relative_to(base_intel)
            and repo_intel_dir != base_intel
            and repo_intel_dir.exists()
        ):
            shutil.rmtree(repo_intel_dir, ignore_errors=True)
            removed["intelligence_snapshots"] += 1
    except Exception as exc:
        logger.debug("cleanup_intelligence_dir_skipped", extra={"error": str(exc), "repo_id": str(repo_id)})

    # Evict only this repository's entries from the in-memory snapshot cache
    try:
        from ai.intelligence.snapshot_manager import RepositoryIntelligenceSnapshotManager

        prefix = f"{repo_id}:"
        for cache_key in [k for k in list(RepositoryIntelligenceSnapshotManager._cache.keys()) if k.startswith(prefix)]:
            RepositoryIntelligenceSnapshotManager._cache.pop(cache_key, None)
    except Exception as exc:
        logger.debug("Failed to clear snapshot cache: %s", exc)

    # 2. Clean temporary clone directories in temp folders
    for temp_base in [
        Path(tempfile.gettempdir()) / "ai_platform_workspaces",
        Path(tempfile.gettempdir()) / "ai_platform_repos",
    ]:
        if temp_base.exists():
            for match_dir in temp_base.glob(f"repo_{repo_id}_*"):
                if match_dir.is_dir():
                    shutil.rmtree(match_dir, ignore_errors=True)
                    removed["clones"] += 1

    # 3. Clean task workspace directories with strict containment validation
    if workspace_paths:
        ws_root = Path(".workspaces").resolve()
        for ws_p in workspace_paths:
            try:
                p = Path(ws_p).resolve()
                if p.is_relative_to(ws_root) and p != ws_root and p.exists():
                    shutil.rmtree(p, ignore_errors=True)
                    removed["task_workspaces"] += 1
            except Exception as exc:
                logger.debug("Failed to remove task workspace %s: %s", ws_p, exc)

    return removed


def cleanup_repository_redis_resources(
    repo_id: uuid.UUID,
    redis_client: Any = None,
) -> dict[str, int]:
    """Invalidate Redis and L1 retrieval cache keys, locks, and queued jobs for a repository."""
    keys_invalidated = 0
    jobs_drained = 0

    # Always evict process-local L1 retrieval cache & index version even if Redis is unavailable
    try:
        from ai.retrieval.cache import invalidate_repository_local_cache

        keys_invalidated += invalidate_repository_local_cache(repo_id)
    except Exception as exc:
        logger.debug("local_retrieval_cache_invalidation_skipped", extra={"error": str(exc), "repo_id": str(repo_id)})

    if redis_client is None:
        try:
            from app.core.redis import get_redis

            redis_client = get_redis()
        except Exception:
            redis_client = None

    if redis_client is None:
        return {"keys_invalidated": keys_invalidated, "jobs_drained": jobs_drained}

    # 1. Invalidate SourceRevisionCache: gh_src:{repo_id}:*
    try:
        from app.integrations.github.cache import SourceRevisionCache

        cache = SourceRevisionCache(redis_client=redis_client)
        cache.invalidate_repository(repo_id)
        keys_invalidated += 1
    except Exception as exc:
        logger.debug("source_revision_cache_invalidation_skipped", extra={"error": str(exc), "repo_id": str(repo_id)})

    # 2. Invalidate RetrievalResultCache across all scopes: retrieval:v2:*:{repo_id}:*
    try:
        cursor = 0
        match_pat = f"retrieval:v2:*:{repo_id}:*"
        while True:
            if hasattr(redis_client, "scan"):
                cursor, keys = redis_client.scan(cursor=cursor, match=match_pat, count=100)
                if keys:
                    redis_client.delete(*keys)
                    keys_invalidated += len(keys)
                if cursor == 0:
                    break
            else:
                break
    except Exception as exc:
        logger.debug("retrieval_cache_invalidation_skipped", extra={"error": str(exc), "repo_id": str(repo_id)})

    # 2b. Delete Redis retrieval index version key
    try:
        if hasattr(redis_client, "delete"):
            redis_client.delete(f"retrieval:index_version:{repo_id}")
    except Exception as exc:
        logger.debug("retrieval_index_version_delete_skipped", extra={"error": str(exc), "repo_id": str(repo_id)})

    # 3. Remove worker repository lock: sync_lock:repo:{repo_id}
    try:
        if hasattr(redis_client, "delete"):
            redis_client.delete(f"sync_lock:repo:{repo_id}")
    except Exception as exc:
        logger.debug("Failed to clear sync_lock for repo %s: %s", repo_id, exc)

    # 4. Drain pending sync jobs for this repository from sync_jobs Redis list
    try:
        if hasattr(redis_client, "lrange") and hasattr(redis_client, "lrem"):
            repo_str = str(repo_id)
            items = redis_client.lrange("sync_jobs", 0, -1)
            if items:
                for item in items:
                    item_str = item.decode("utf-8") if isinstance(item, bytes) else str(item)
                    if f'"repository_id": "{repo_str}"' in item_str or f'"repository_id":"{repo_str}"' in item_str:
                        redis_client.lrem("sync_jobs", 0, item)
                        jobs_drained += 1
    except Exception as exc:
        logger.debug("sync_jobs_queue_purge_skipped", extra={"error": str(exc), "repo_id": str(repo_id)})

    return {"keys_invalidated": keys_invalidated, "jobs_drained": jobs_drained}


def detect_zero_chunk_synced_repositories(
    db: Session,
    *,
    limit: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Read-only query identifying SYNCED repositories that have files but zero persisted code chunks (SYNC-003)."""
    from app.models.code_chunk import CodeChunk

    file_counts_sq = (
        select(
            RepositoryFile.repository_id.label("repository_id"),
            func.count(RepositoryFile.id).label("actual_file_count"),
        )
        .where(func.coalesce(RepositoryFile.size_bytes, 0) > 0)
        .group_by(RepositoryFile.repository_id)
        .subquery()
    )
    chunk_counts_sq = (
        select(
            CodeChunk.repository_id.label("repository_id"),
            func.count(CodeChunk.id).label("actual_chunk_count"),
        )
        .group_by(CodeChunk.repository_id)
        .subquery()
    )

    stmt = (
        select(Repository, file_counts_sq.c.actual_file_count)
        .join(file_counts_sq, file_counts_sq.c.repository_id == Repository.id)
        .outerjoin(chunk_counts_sq, chunk_counts_sq.c.repository_id == Repository.id)
        .where(
            Repository.sync_status == SyncStatus.SYNCED,
            file_counts_sq.c.actual_file_count > 0,
            func.coalesce(chunk_counts_sq.c.actual_chunk_count, 0) == 0,
        )
        .order_by(Repository.created_at.asc(), Repository.id.asc())
    )
    if limit is not None and limit > 0:
        stmt = stmt.limit(limit)

    rows = db.execute(stmt).all()
    results: list[dict[str, Any]] = []
    for repo, actual_file_count in rows:
        sync_val = repo.sync_status.value if hasattr(repo.sync_status, "value") else str(repo.sync_status)
        results.append(
            {
                "repository_id": repo.id,
                "user_id": repo.user_id,
                "owner": repo.owner,
                "name": repo.name,
                "full_name": f"{repo.owner}/{repo.name}",
                "sync_status": sync_val,
                "stored_file_count": int(getattr(repo, "file_count", 0) or 0),
                "stored_chunk_count": int(getattr(repo, "chunk_count", 0) or 0),
                "actual_file_count": int(actual_file_count or 0),
                "actual_chunk_count": 0,
                "last_indexed_commit_sha": repo.last_indexed_commit_sha,
                "last_synced_at": repo.last_synced_at.isoformat() if repo.last_synced_at else None,
            }
        )
    return results
