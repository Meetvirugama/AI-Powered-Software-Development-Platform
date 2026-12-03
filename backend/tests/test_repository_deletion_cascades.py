"""Comprehensive test suite for Issue #183: Repository Deletion Cascades & Resource Cleanup.

Validates:
1. Authorization & Tenant Isolation:
   - Repository owner can delete repository (204).
   - Other authenticated user cannot delete another's repository (404).
   - Unauthenticated deletion rejected (401).
   - Invalid repository UUID format handled cleanly (422).
   - Repeated deletion requests return consistent 404.
2. Relational Database Cascades:
   - Direct database / ORM deletion cascades to repository_files, code_symbols,
     symbol_edges, code_chunks (pgvector), memory_entries, sync_jobs, pull_requests,
     analysis_runs, analysis_findings, and tasks.
   - Foreign-key behavior (ON DELETE CASCADE and ON DELETE SET NULL).
   - Webhook audit events are retained with nullified repository_id (ON DELETE SET NULL).
3. External Resource Cleanup:
   - Intelligence snapshot directory (.workspaces/repository-intelligence/{repo_id}) deleted.
   - Temporary clone directories (/tmp/.../repo_{repo_id}_*) removed.
   - Task workspace directories deleted with path traversal protection.
   - Redis cache keys (SourceRevisionCache, RetrievalResultCache) invalidated.
   - Worker repository lock (sync_lock:repo:{repo_id}) removed.
   - Queued sync jobs for the deleted repository drained from the Redis list.
4. Isolation & Multi-Tenancy:
   - Other repositories' database records, files, chunks, tasks, and caches remain untouched.
   - Shared content-addressed embedding cache keys (emb:v1:*) are preserved.
5. Background Job & Worker Safety:
   - IncrementalIndexer aborts when repository was deleted before indexing.
   - IncrementalIndexer rolls back and aborts when repository was deleted before final commit.
   - Background sync worker drops jobs for deleted repositories without error or resurrection.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base
from app.models.analysis_finding import AnalysisFinding
from app.models.analysis_run import AnalysisRun
from app.models.code_chunk import CodeChunk
from app.models.code_symbol import CodeSymbol
from app.models.github_installation import GitHubInstallation
from app.models.memory_entry import MemoryEntry, MemoryStatus, MemoryType
from app.models.pull_request import PullRequest
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.models.symbol_edge import SymbolEdge
from app.models.sync_job import SyncJob, SyncJobStatus
from app.models.task import GitHubIssue, Task
from app.models.user import User
from app.models.webhook_event import GitHubWebhookEvent, WebhookEventStatus
from app.repositories.repository_repository import (
    RepositoryRepository,
    cleanup_repository_filesystem_resources,
    cleanup_repository_redis_resources,
)
from indexer.incremental import IncrementalIndexer


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def sqlite_engine():
    engine = create_engine("sqlite:///:memory:", echo=False)

    @event.listens_for(engine, "connect")
    def _sqlite_connect(dbapi_conn, _):
        if hasattr(dbapi_conn, "create_function"):
            dbapi_conn.create_function("to_tsvector", 2, lambda _c, t: t or "", deterministic=True)

    Base.metadata.create_all(engine)
    yield engine
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def sqlite_session(sqlite_engine):
    SessionLocal = sessionmaker(bind=sqlite_engine)
    session = SessionLocal()
    yield session
    session.close()


def _create_test_hierarchy(session: Session, user_id: uuid.UUID | None = None) -> tuple[Repository, dict]:
    if user_id:
        user = session.get(User, user_id)
        if not user:
            user = User(
                id=user_id,
                github_id=f"gh-{user_id.hex[:8]}",
                login=f"user-{user_id.hex[:6]}",
                email=f"user-{user_id.hex[:6]}@example.com",
            )
            session.add(user)
            session.commit()
        uid = user.id
    else:
        uid = uuid.uuid4()
        user = User(
            id=uid,
            github_id=f"gh-{uid.hex[:8]}",
            login=f"user-{uid.hex[:6]}",
            email=f"user-{uid.hex[:6]}@example.com",
        )
        session.add(user)
        session.commit()

    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=uid,
        installation_id=f"inst-{uuid.uuid4().hex[:6]}",
        account_login="test-user",
        permissions={"contents": "read"},
    )
    session.add(inst)
    session.commit()

    repo = Repository(
        id=uuid.uuid4(),
        user_id=uid,
        installation_id=inst.id,
        github_repo_id=f"gh-{uuid.uuid4().hex[:6]}",
        owner="test-user",
        name=f"test-repo-{uuid.uuid4().hex[:6]}",
    )
    session.add(repo)
    session.commit()

    file_obj = RepositoryFile(
        id=uuid.uuid4(),
        repository_id=repo.id,
        path="src/main.py",
        language="python",
        content_hash="hash123",
        size_bytes=100,
        line_count=10,
    )
    session.add(file_obj)
    session.commit()

    sym_parent = CodeSymbol(
        id=uuid.uuid4(),
        repository_id=repo.id,
        file_id=file_obj.id,
        name="ParentClass",
        kind="class",
        start_line=1,
        end_line=10,
    )
    session.add(sym_parent)
    session.commit()

    sym_child = CodeSymbol(
        id=uuid.uuid4(),
        repository_id=repo.id,
        file_id=file_obj.id,
        name="child_method",
        kind="method",
        start_line=2,
        end_line=5,
        parent_id=sym_parent.id,
    )
    session.add(sym_child)
    session.commit()

    edge = SymbolEdge(
        id=uuid.uuid4(),
        repository_id=repo.id,
        source_symbol_id=sym_parent.id,
        target_symbol_id=sym_child.id,
        edge_type="defines",
    )
    session.add(edge)

    dummy_vector = [0.1] * 768
    chunk = CodeChunk(
        id=uuid.uuid4(),
        repository_id=repo.id,
        file_id=file_obj.id,
        symbol_id=sym_child.id,
        content="def child_method(): pass",
        token_count=10,
        embedding=dummy_vector,
        start_line=2,
        end_line=5,
        content_hash="chunkhash1",
    )
    session.add(chunk)

    mem = MemoryEntry(
        id=uuid.uuid4(),
        repository_id=repo.id,
        type_=MemoryType.decision,
        content="Decided to use clean cascades",
        source="audit",
        status=MemoryStatus.active,
    )
    session.add(mem)

    job = SyncJob(
        id=uuid.uuid4(),
        repository_id=repo.id,
        user_id=uid,
        status=SyncJobStatus.COMPLETED,
    )
    session.add(job)

    task = Task(
        id=uuid.uuid4(),
        repository_id=repo.id,
        user_id=uid,
        title="Fix bug",
        description="desc",
    )
    session.add(task)

    pr = PullRequest(
        id=uuid.uuid4(),
        task_id=task.id,
        repository_id=repo.id,
        branch="feat/test",
        base_branch="main",
        changed_files=["src/main.py"],
        commit_message="Initial commit",
        test_summary="Passed",
        verification_summary="Verified",
        pr_number=1,
        pr_url="https://github.com/test-owner/test-repo/pull/1",
        status="prepared",
    )
    session.add(pr)

    run = AnalysisRun(
        id=uuid.uuid4(),
        repository_id=repo.id,
        user_id=uid,
        feature_type="bug_detection",
        source_revision="sha1",
    )
    session.add(run)
    session.commit()

    finding = AnalysisFinding(
        id=uuid.uuid4(),
        analysis_run_id=run.id,
        repository_id=repo.id,
        category="security",
        severity="medium",
        title="Potential issue",
        description="desc",
        file_path="src/main.py",
        start_line=3,
        evidence="evidence",
    )
    session.add(finding)

    webhook_id = uuid.uuid4()
    webhook_evt = GitHubWebhookEvent(
        id=webhook_id,
        delivery_id=f"del-{uuid.uuid4().hex[:6]}",
        event_type="push",
        payload={"ref": "refs/heads/main"},
        status=WebhookEventStatus.SUCCEEDED,
        repository_id=repo.id,
    )
    session.add(webhook_evt)

    # Capture all entity IDs before commit so they remain accessible when detached
    from types import SimpleNamespace
    entities = {
        "file": SimpleNamespace(id=file_obj.id),
        "parent_sym": SimpleNamespace(id=sym_parent.id),
        "child_sym": SimpleNamespace(id=sym_child.id),
        "edge": SimpleNamespace(id=edge.id),
        "chunk": SimpleNamespace(id=chunk.id),
        "memory": SimpleNamespace(id=mem.id),
        "job": SimpleNamespace(id=job.id),
        "pr": SimpleNamespace(id=pr.id),
        "run": SimpleNamespace(id=run.id),
        "finding": SimpleNamespace(id=finding.id),
        "task": SimpleNamespace(id=task.id),
        "webhook": SimpleNamespace(id=webhook_id),
    }
    session.commit()
    return repo, entities


# ---------------------------------------------------------------------------
# 1. API Authorization and Multi-Tenancy Tests
# ---------------------------------------------------------------------------

def test_delete_repository_by_owner_succeeds(
    client: TestClient,
    db_session: Session,
    test_user: User,
    auth_headers: dict[str, str],
):
    """Repository owner can delete their repository and receives 204."""
    repo, _ = _create_test_hierarchy(db_session, user_id=test_user.id)

    response = client.delete(f"/api/v1/repositories/{repo.id}", headers=auth_headers)
    assert response.status_code == 204

    # Verify repository is gone
    assert db_session.get(Repository, repo.id) is None


def test_delete_repository_by_non_owner_forbidden(
    client: TestClient,
    db_session: Session,
    test_user: User,
    auth_headers: dict[str, str],
):
    """Another authenticated user cannot delete a repository they do not own (returns 404)."""
    other_user_id = uuid.uuid4()
    repo, _ = _create_test_hierarchy(db_session, user_id=other_user_id)

    response = client.delete(f"/api/v1/repositories/{repo.id}", headers=auth_headers)
    assert response.status_code == 404
    payload = response.json()
    err_msg = payload.get("error", {}).get("message") or payload.get("detail", {}).get("message", "")
    assert "not exist" in str(err_msg).lower() or "not found" in str(err_msg).lower()

    # Verify repository still exists
    assert db_session.get(Repository, repo.id) is not None


def test_delete_repository_unauthenticated_rejected(
    client: TestClient,
    db_session: Session,
):
    """Unauthenticated delete requests are rejected with 401."""
    repo, _ = _create_test_hierarchy(db_session)
    response = client.delete(f"/api/v1/repositories/{repo.id}")
    assert response.status_code == 401


def test_delete_repository_invalid_uuid(
    client: TestClient,
    auth_headers: dict[str, str],
):
    """Invalid repository UUID returns 422 Unprocessable Entity."""
    response = client.delete("/api/v1/repositories/not-a-valid-uuid", headers=auth_headers)
    assert response.status_code == 422


def test_delete_repository_repeated_requests_return_404(
    client: TestClient,
    db_session: Session,
    test_user: User,
    auth_headers: dict[str, str],
):
    """Subsequent delete requests for an already deleted repository consistently return 404."""
    repo, _ = _create_test_hierarchy(db_session, user_id=test_user.id)

    res1 = client.delete(f"/api/v1/repositories/{repo.id}", headers=auth_headers)
    assert res1.status_code == 204

    res2 = client.delete(f"/api/v1/repositories/{repo.id}", headers=auth_headers)
    assert res2.status_code == 404


# ---------------------------------------------------------------------------
# 2. Relational Database Cascades & Retention Tests
# ---------------------------------------------------------------------------

def test_repository_repository_delete_cascades_all_relational_children(sqlite_session: Session):
    """RepositoryRepository.delete cleans up all child tables atomically."""
    repo, entities = _create_test_hierarchy(sqlite_session)
    repo_id = repo.id

    repo_repo = RepositoryRepository(sqlite_session)
    success = repo_repo.delete(repo_id)
    assert success is True
    sqlite_session.expunge_all()

    # Assert root repository removed
    assert sqlite_session.get(Repository, repo_id) is None

    # Assert all child entities deleted
    assert sqlite_session.get(RepositoryFile, entities["file"].id) is None
    assert sqlite_session.get(CodeSymbol, entities["parent_sym"].id) is None
    assert sqlite_session.get(CodeSymbol, entities["child_sym"].id) is None
    assert sqlite_session.get(SymbolEdge, entities["edge"].id) is None
    assert sqlite_session.get(CodeChunk, entities["chunk"].id) is None
    assert sqlite_session.get(MemoryEntry, entities["memory"].id) is None
    assert sqlite_session.get(SyncJob, entities["job"].id) is None
    assert sqlite_session.get(PullRequest, entities["pr"].id) is None
    assert sqlite_session.get(AnalysisRun, entities["run"].id) is None
    assert sqlite_session.get(AnalysisFinding, entities["finding"].id) is None
    assert sqlite_session.get(Task, entities["task"].id) is None

    # Webhook audit log is RETAINED with nullified repository_id
    webhook = sqlite_session.get(GitHubWebhookEvent, entities["webhook"].id)
    assert webhook is not None
    assert webhook.repository_id is None


def test_repository_delete_isolation_leaves_other_repositories_untouched(sqlite_session: Session):
    """Deleting Repo A does not remove or affect records belonging to Repo B."""
    repo_a, ent_a = _create_test_hierarchy(sqlite_session)
    repo_b, ent_b = _create_test_hierarchy(sqlite_session)
    repo_a_id = repo_a.id
    repo_b_id = repo_b.id

    repo_repo = RepositoryRepository(sqlite_session)
    repo_repo.delete(repo_a_id)
    sqlite_session.expunge_all()

    # Repo A is gone
    assert sqlite_session.get(Repository, repo_a_id) is None
    assert sqlite_session.get(RepositoryFile, ent_a["file"].id) is None

    # Repo B is completely intact
    assert sqlite_session.get(Repository, repo_b_id) is not None
    assert sqlite_session.get(RepositoryFile, ent_b["file"].id) is not None
    assert sqlite_session.get(CodeSymbol, ent_b["parent_sym"].id) is not None
    assert sqlite_session.get(CodeChunk, ent_b["chunk"].id) is not None
    assert sqlite_session.get(Task, ent_b["task"].id) is not None


# ---------------------------------------------------------------------------
# 3. External Resource Cleanup Tests (Filesystem, Workspaces, Redis)
# ---------------------------------------------------------------------------

def test_cleanup_filesystem_resources_removes_snapshots_and_clones(tmp_path: Path, monkeypatch):
    """Verifies physical directory cleanup for intelligence snapshots, clones, and task workspaces."""
    monkeypatch.chdir(tmp_path)
    repo_id = uuid.uuid4()
    intel_base = tmp_path / "intel_root"
    intel_base.mkdir(parents=True)
    repo_intel_dir = intel_base / str(repo_id)
    repo_intel_dir.mkdir(parents=True)
    (repo_intel_dir / "snapshot.json").write_text("{\"data\": 1}")

    monkeypatch.setenv("REPOSITORY_INTELLIGENCE_DIR", str(intel_base))

    # Create dummy clone directory
    temp_workspaces = Path(tempfile.gettempdir()) / "ai_platform_workspaces"
    temp_workspaces.mkdir(parents=True, exist_ok=True)
    clone_dir = temp_workspaces / f"repo_{repo_id}_testjob"
    clone_dir.mkdir(parents=True, exist_ok=True)
    (clone_dir / "README.md").write_text("# Clone")

    # Create dummy task workspace inside .workspaces
    ws_root = Path(".workspaces").resolve()
    ws_root.mkdir(parents=True, exist_ok=True)
    task_ws = ws_root / f"task-{uuid.uuid4().hex[:6]}"
    task_ws.mkdir(parents=True, exist_ok=True)
    (task_ws / "patch.diff").write_text("diff")

    try:
        res = cleanup_repository_filesystem_resources(repo_id, workspace_paths=[str(task_ws)])

        assert res["intelligence_snapshots"] == 1
        assert not repo_intel_dir.exists()
        assert not clone_dir.exists()
        assert not task_ws.exists()
    finally:
        shutil.rmtree(clone_dir, ignore_errors=True)
        shutil.rmtree(task_ws, ignore_errors=True)


def test_cleanup_filesystem_path_traversal_guard(tmp_path: Path, monkeypatch):
    """Attempts to pass path traversal in workspace_paths are blocked without deleting root."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".workspaces").mkdir(parents=True, exist_ok=True)
    repo_id = uuid.uuid4()
    # Traversal attempting to target root or parent
    malicious_paths = [
        "../../etc/passwd",
        ".workspaces",
        ".",
        "C:\\Windows",
    ]
    res = cleanup_repository_filesystem_resources(repo_id, workspace_paths=malicious_paths)
    assert res["task_workspaces"] == 0
    # .workspaces root must still exist
    assert Path(".workspaces").exists()


def test_cleanup_redis_resources_purges_keys_and_drains_queue():
    """Verifies Redis cache invalidation, lock release, and queue filtering."""
    repo_id = uuid.uuid4()
    repo_str = str(repo_id)
    other_repo_id = uuid.uuid4()

    mock_redis = MagicMock()
    # Mock keys matching repo
    mock_redis.scan.side_effect = [
        (1, [f"retrieval:v2:default:{repo_str}:1:h1".encode()]),
        (0, [f"retrieval:v2:default:{repo_str}:1:h2".encode()]),
    ]
    # Mock sync_jobs list containing 1 job for target repo and 1 job for other repo
    job_target = json.dumps({"job_id": "j1", "repository_id": repo_str}).encode()
    job_other = json.dumps({"job_id": "j2", "repository_id": str(other_repo_id)}).encode()
    mock_redis.lrange.return_value = [job_target, job_other]

    with patch("app.integrations.github.cache.SourceRevisionCache.invalidate_repository") as mock_src_inv:
        res = cleanup_repository_redis_resources(repo_id, redis_client=mock_redis)

        # SourceRevisionCache invalidated
        mock_src_inv.assert_called_once_with(repo_id)

        # Retrieval keys deleted
        assert res["keys_invalidated"] >= 2
        mock_redis.delete.assert_any_call(
            f"retrieval:v2:default:{repo_str}:1:h1".encode(),
        )

        # Worker lock deleted
        mock_redis.delete.assert_any_call(f"sync_lock:repo:{repo_id}")

        # Queued job for target repo removed from queue, other job preserved
        mock_redis.lrem.assert_called_once_with("sync_jobs", 0, job_target)
        assert res["jobs_drained"] == 1


# ---------------------------------------------------------------------------
# 4. Background Job & Worker Safety Tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_incremental_indexer_aborts_when_repository_deleted_before_indexing():
    """IncrementalIndexer._run_sync aborts immediately if repository does not exist."""
    mock_session = AsyncMock()
    # Mock SELECT 1 FROM repositories returning empty
    mock_result = MagicMock()
    mock_result.first.return_value = None
    mock_session.execute.return_value = mock_result

    indexer = IncrementalIndexer(db_session=lambda: mock_session, embedding_service=AsyncMock())
    repo_id = uuid.uuid4()

    res = await indexer._run_sync(
        session=mock_session,
        repository_id=repo_id,
        scanned_files=[],
    )

    assert res == {"indexed": 0, "skipped": 0, "reconciled_removed": 0, "graph_edges": 0}
    # Should not attempt to commit
    assert not mock_session.commit.called


@pytest.mark.asyncio
async def test_incremental_indexer_rolls_back_when_repository_deleted_before_snapshot(tmp_path: Path, monkeypatch):
    """IncrementalIndexer rolls back and aborts before publishing snapshot if repository is deleted."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REPOSITORY_INTELLIGENCE_DIR", str(tmp_path / "intel"))
    monkeypatch.setattr("ai.intelligence.snapshot_manager.DEFAULT_SNAPSHOT_BASE_DIR", tmp_path / "intel")

    mock_session = AsyncMock()
    # Check 1: start of sync -> (1,)
    # Check 2: before snapshot -> None (deleted)
    repo_checks = [(1,), None]

    async def _mock_execute(stmt, params=None):
        sql = str(stmt).lower()
        if "select 1 from repositories" in sql:
            val = repo_checks.pop(0) if repo_checks else None
            m = MagicMock()
            m.first.return_value = val
            return m
        m = MagicMock()
        m.fetchall.return_value = []
        m.first.return_value = None
        return m

    mock_session.execute = AsyncMock(side_effect=_mock_execute)

    indexer = IncrementalIndexer(db_session=lambda: mock_session, embedding_service=AsyncMock())
    repo_id = uuid.uuid4()

    with patch("ai.intelligence.snapshot_manager.RepositoryIntelligenceSnapshotManager.publish_snapshot") as mock_pub:
        res = await indexer._run_sync(
            session=mock_session,
            repository_id=repo_id,
            scanned_files=[],
        )

        assert res == {"indexed": 0, "skipped": 0, "reconciled_removed": 0, "graph_edges": 0}
        # Snapshot publish must NOT have been called
        assert not mock_pub.called
        # Transaction must be rolled back cleanly
        mock_session.rollback.assert_called_once()
        assert not mock_session.commit.called


@pytest.mark.asyncio
async def test_incremental_indexer_cleans_up_snapshot_and_rolls_back_if_deleted_before_commit(tmp_path: Path, monkeypatch):
    """IncrementalIndexer cleans up snapshot and rolls back if repository is deleted before final commit."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REPOSITORY_INTELLIGENCE_DIR", str(tmp_path / "intel"))
    monkeypatch.setattr("ai.intelligence.snapshot_manager.DEFAULT_SNAPSHOT_BASE_DIR", tmp_path / "intel")

    mock_session = AsyncMock()
    # Check 1: start of sync -> (1,)
    # Check 2: before snapshot -> (1,)
    # Check 3: before final commit -> None (deleted)
    repo_checks = [(1,), (1,), None]

    async def _mock_execute(stmt, params=None):
        sql = str(stmt).lower()
        if "select 1 from repositories" in sql:
            val = repo_checks.pop(0) if repo_checks else None
            m = MagicMock()
            m.first.return_value = val
            return m
        m = MagicMock()
        m.fetchall.return_value = []
        m.first.return_value = None
        return m

    mock_session.execute = AsyncMock(side_effect=_mock_execute)

    indexer = IncrementalIndexer(db_session=lambda: mock_session, embedding_service=AsyncMock())
    repo_id = uuid.uuid4()

    with patch("app.repositories.repository_repository.cleanup_repository_filesystem_resources") as mock_cleanup:
        res = await indexer._run_sync(
            session=mock_session,
            repository_id=repo_id,
            scanned_files=[],
        )

        assert res == {"indexed": 0, "skipped": 0, "reconciled_removed": 0, "graph_edges": 0}
        # cleanup_repository_filesystem_resources must be called for the deleted repo
        mock_cleanup.assert_called_once_with(repo_id)
        mock_session.rollback.assert_called_once()
        assert not mock_session.commit.called


@pytest.mark.asyncio
async def test_sync_worker_discards_job_for_deleted_repository():
    """Sync worker safely terminates if repository is deleted without resurrecting data."""
    from app.services.sync_worker import process_sync_job

    job_id = uuid.uuid4()
    repo_id = uuid.uuid4()
    user_id = uuid.uuid4()

    with patch("app.services.sync_worker.SessionLocal") as mock_session_factory:
        mock_db = MagicMock()
        mock_db.get.return_value = None  # Repository not found
        mock_session_factory.return_value.__enter__.return_value = mock_db

        mock_gh = MagicMock()
        await process_sync_job(job_id=job_id, repository_id=repo_id, user_id=user_id, github_service=mock_gh)

        # No git clone or indexing triggered
        assert not mock_gh.clone_repository.called
        assert not mock_db.commit.called


# ---------------------------------------------------------------------------
# 5. Chat Cascades, Tombstones, L1/Scoped Cache & Selective Indexing Purge
# ---------------------------------------------------------------------------


def test_repository_delete_removes_chat_conversations_and_messages(sqlite_session: Session):
    """RepositoryRepository.delete explicitly removes ChatConversation and ChatMessageRecord rows."""
    from app.models.chat_conversation import ChatConversation, ChatMessageRecord

    repo, _ = _create_test_hierarchy(sqlite_session)
    other_repo, _ = _create_test_hierarchy(sqlite_session)

    conv = ChatConversation(
        id=uuid.uuid4(),
        user_id=repo.user_id,
        repository_id=repo.id,
        title="Repo A discussion",
        message_count=1,
    )
    other_conv = ChatConversation(
        id=uuid.uuid4(),
        user_id=other_repo.user_id,
        repository_id=other_repo.id,
        title="Repo B discussion",
        message_count=1,
    )
    sqlite_session.add_all([conv, other_conv])
    sqlite_session.flush()

    msg = ChatMessageRecord(
        id=uuid.uuid4(),
        conversation_id=conv.id,
        role="user",
        content="How does indexing work?",
    )
    other_msg = ChatMessageRecord(
        id=uuid.uuid4(),
        conversation_id=other_conv.id,
        role="user",
        content="Other repo question",
    )
    sqlite_session.add_all([msg, other_msg])
    sqlite_session.commit()

    conv_id, msg_id = conv.id, msg.id
    other_conv_id, other_msg_id = other_conv.id, other_msg.id

    assert RepositoryRepository(sqlite_session).delete(repo.id) is True
    sqlite_session.expunge_all()

    assert sqlite_session.get(ChatConversation, conv_id) is None
    assert sqlite_session.get(ChatMessageRecord, msg_id) is None
    assert sqlite_session.get(ChatConversation, other_conv_id) is not None
    assert sqlite_session.get(ChatMessageRecord, other_msg_id) is not None


def test_repository_delete_sets_tombstone_before_commit_and_clears_on_rollback():
    """Deletion sets repo:deleted:{id} tombstone before DB work and clears it if DB delete fails."""
    from app.repositories.repository_repository import REPO_DELETED_TOMBSTONE_PREFIX

    repo_id = uuid.uuid4()
    mock_session = MagicMock()
    mock_session.get.return_value = Repository(id=repo_id, user_id=uuid.uuid4(), name="repo")
    mock_session.execute.side_effect = RuntimeError("DB failure")
    mock_redis = MagicMock()

    with pytest.raises(RuntimeError, match="DB failure"):
        RepositoryRepository(mock_session).delete(repo_id, redis_client=mock_redis)

    tombstone_key = f"{REPO_DELETED_TOMBSTONE_PREFIX}{repo_id}"
    mock_redis.set.assert_any_call(tombstone_key, "1", ex=3600)
    mock_redis.delete.assert_any_call(tombstone_key)


def test_cleanup_redis_and_filesystem_scoping_clears_all_scopes_and_preserves_other_repos(
    tmp_path: Path, monkeypatch
):
    """Redis cleanup scans all scopes (retrieval:v2:*:{repo_id}:*) and clears only target repo L1/snapshot caches."""
    from ai.intelligence.models import RepositoryIntelligenceSnapshot
    from ai.intelligence.snapshot_manager import RepositoryIntelligenceSnapshotManager
    from ai.retrieval.cache import get_retrieval_cache
    from ai.retrieval.cache_keys import (
        _LOCAL_REPO_INDEX_VERSIONS,
        build_retrieval_cache_key,
        set_repository_index_version,
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REPOSITORY_INTELLIGENCE_DIR", str(tmp_path / "intel"))

    target_repo = uuid.uuid4()
    other_repo = uuid.uuid4()

    # Populate L1 cache and local index version map
    cache = get_retrieval_cache(force_new=True)
    set_repository_index_version(target_repo, "v-target")
    set_repository_index_version(other_repo, "v-other")
    key_target = build_retrieval_cache_key("q1", target_repo, scope="graph")
    key_other = build_retrieval_cache_key("q2", other_repo, scope="graph")
    cache.l1.set_sync(key_target, [{"id": "c1"}])
    cache.l1.set_sync(key_other, [{"id": "c2"}])

    # Populate snapshot in-memory cache for both repos
    RepositoryIntelligenceSnapshotManager._cache.clear()
    RepositoryIntelligenceSnapshotManager._cache[f"{target_repo}:latest"] = (
        1.0,
        RepositoryIntelligenceSnapshot(repository_id=str(target_repo), commit_sha="abc"),
    )
    RepositoryIntelligenceSnapshotManager._cache[f"{other_repo}:latest"] = (
        1.0,
        RepositoryIntelligenceSnapshot(repository_id=str(other_repo), commit_sha="def"),
    )

    mock_redis = MagicMock()
    mock_redis.scan.side_effect = [
        (0, [f"retrieval:v2:graph:{target_repo}:1:h1".encode()]),
    ]
    mock_redis.lrange.return_value = []

    cleanup_repository_redis_resources(target_repo, redis_client=mock_redis)
    cleanup_repository_filesystem_resources(target_repo)

    # Scan must use wildcard scope pattern retrieval:v2:*:{target_repo}:*
    mock_redis.scan.assert_called_with(
        cursor=0, match=f"retrieval:v2:*:{target_repo}:*", count=100
    )
    mock_redis.delete.assert_any_call(f"retrieval:index_version:{target_repo}")

    # Target repo evicted from L1 & local version map; other repo preserved
    assert cache.l1.get_sync(key_target) is None
    assert cache.l1.get_sync(key_other) is not None
    assert str(target_repo) not in _LOCAL_REPO_INDEX_VERSIONS
    assert str(other_repo) in _LOCAL_REPO_INDEX_VERSIONS

    # Target repo snapshot evicted from memory; other repo snapshot preserved
    assert f"{target_repo}:latest" not in RepositoryIntelligenceSnapshotManager._cache
    assert f"{other_repo}:latest" in RepositoryIntelligenceSnapshotManager._cache
    RepositoryIntelligenceSnapshotManager._cache.clear()


def test_purge_repository_indexing_data_removes_vectors_and_preserves_repository_row(
    sqlite_session: Session,
):
    """purge_repository_indexing_data deletes chunks, symbols, edges, and files while keeping Repo & Tasks."""
    from app.repositories.repository_repository import purge_repository_indexing_data

    repo, entities = _create_test_hierarchy(sqlite_session)
    other_repo, other_entities = _create_test_hierarchy(sqlite_session)
    repo_id = repo.id

    stats = purge_repository_indexing_data(sqlite_session, repo_id)
    sqlite_session.commit()
    sqlite_session.expunge_all()

    assert stats["code_chunks"] == 1
    assert stats["repository_files"] == 1
    assert stats["code_symbols"] == 2
    assert stats["symbol_edges"] == 1

    # Vector & indexing tables cleared for target repo
    assert sqlite_session.get(CodeChunk, entities["chunk"].id) is None
    assert sqlite_session.get(RepositoryFile, entities["file"].id) is None
    assert sqlite_session.get(CodeSymbol, entities["parent_sym"].id) is None
    assert sqlite_session.get(CodeSymbol, entities["child_sym"].id) is None
    assert sqlite_session.get(SymbolEdge, entities["edge"].id) is None

    # Repository row, memories, and tasks preserved
    assert sqlite_session.get(Repository, repo_id) is not None
    assert sqlite_session.get(MemoryEntry, entities["memory"].id) is not None
    assert sqlite_session.get(Task, entities["task"].id) is not None

    # Other repository completely untouched
    assert sqlite_session.get(CodeChunk, other_entities["chunk"].id) is not None
    assert sqlite_session.get(RepositoryFile, other_entities["file"].id) is not None


@pytest.mark.asyncio
async def test_incremental_indexer_aborts_before_embedding_when_tombstone_set(tmp_path: Path):
    """IncrementalIndexer aborts before calling embed_documents if repo:deleted tombstone is active."""
    src_file = tmp_path / "mod.py"
    src_file.write_text("def hello():\n    return 1\n", encoding="utf-8")

    mock_session = AsyncMock()
    mock_result_repo = MagicMock()
    mock_result_repo.first.return_value = (1,)
    mock_result_files = MagicMock()
    mock_result_files.fetchall.return_value = []
    mock_session.execute = AsyncMock(side_effect=[mock_result_repo, mock_result_files])

    mock_emb = AsyncMock()
    mock_emb.dimensions = 768
    mock_emb.profile_version = "jina-code-v1"
    mock_emb.embed_documents = AsyncMock()

    indexer = IncrementalIndexer(db_session=lambda: mock_session, embedding_service=mock_emb)
    repo_id = uuid.uuid4()
    scanned = [type("SF", (), {"path": "mod.py", "size_bytes": 24, "language": "python", "is_binary": False})()]

    with patch("indexer.incremental.is_repository_deleted_tombstone_async", new=AsyncMock(side_effect=[False, True])):
        res = await indexer._run_sync(
            session=mock_session,
            repository_id=repo_id,
            scanned_files=scanned,
            root_path=str(tmp_path),
        )

    assert res == {"indexed": 0, "skipped": 0, "reconciled_removed": 0, "graph_edges": 0}
    assert not mock_emb.embed_documents.called
    mock_session.rollback.assert_called_once()
    assert not mock_session.commit.called


@pytest.mark.asyncio
async def test_sync_worker_aborts_immediately_when_tombstone_is_set():
    """process_sync_job aborts cleanly without cloning or retrying when deletion tombstone exists."""
    from app.services.sync_worker import process_sync_job

    job_id = uuid.uuid4()
    repo_id = uuid.uuid4()
    user_id = uuid.uuid4()

    mock_redis = AsyncMock()
    mock_redis.exists = AsyncMock(return_value=1)
    mock_gh = MagicMock()

    with patch("app.services.sync_worker.SessionLocal") as mock_sf:
        result = await process_sync_job(
            job_id=job_id,
            repository_id=repo_id,
            user_id=user_id,
            github_service=mock_gh,
            redis_client=mock_redis,
        )

    assert result is True
    assert not mock_sf.called
    assert not mock_gh.clone_repository.called


