"""Regression tests for zero-chunk SYNCED repository detection and recovery (SYNC-003)."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from app.core.database import Base
from app.models.code_chunk import CodeChunk
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.models.sync_job import SyncJob, SyncJobStatus
from app.models.user import User
from app.repositories.repository_repository import detect_zero_chunk_synced_repositories
from app.services.repository_sync import RedisSyncJobQueue
from scripts.recover_zero_chunk_repos import build_parser, main, run_recovery
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool


def _make_sqlite_session_factory() -> tuple[Any, sessionmaker]:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for table in Base.metadata.tables.values():
        pg_indexes = [
            idx
            for idx in list(table.indexes)
            if any(
                "to_tsvector" in str(getattr(expr, "text", expr))
                or idx.dialect_options.get("postgresql", {}).get("using") in ("hnsw", "gin")
                for expr in idx.expressions
            )
        ]
        for idx in pg_indexes:
            table.indexes.remove(idx)
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(autocommit=False, autoflush=False, bind=engine)


class _RecordingRedis:
    def __init__(self) -> None:
        self.items: list[tuple[str, str]] = []

    def rpush(self, queue_name: str, payload: str) -> int:
        self.items.append((queue_name, payload))
        return len(self.items)


def _seed_user(db: Session) -> tuple[User, GitHubInstallation]:
    user = User(
        id=uuid4(),
        github_id=f"gh-{uuid4().hex[:8]}",
        login=f"owner-{uuid4().hex[:6]}",
        email=f"rec-{uuid4().hex[:6]}@example.com",
    )
    inst = GitHubInstallation(
        id=uuid4(),
        user_id=user.id,
        installation_id=str(uuid4().int % 10_000_000_000),
        account_login="test-org",
        permissions={"contents": "read"},
    )
    db.add_all([user, inst])
    db.commit()
    return user, inst


def _add_repo_with_files(
    db: Session,
    *,
    user: User,
    inst: GitHubInstallation,
    name: str,
    sync_status: SyncStatus,
    num_files: int,
    num_chunks: int,
    stored_file_count: int = 0,
    stored_chunk_count: int = 0,
) -> Repository:
    repo = Repository(
        id=uuid4(),
        user_id=user.id,
        installation_id=inst.id,
        github_repo_id=str(uuid4().int % 1_000_000_000),
        owner="test-org",
        name=name,
        default_branch="main",
        sync_status=sync_status,
        file_count=stored_file_count,
        chunk_count=stored_chunk_count,
    )
    db.add(repo)
    db.flush()

    first_file = None
    for idx in range(num_files):
        rf = RepositoryFile(
            id=uuid4(),
            repository_id=repo.id,
            path=f"src/file_{idx}.py",
            language="python",
            size_bytes=32,
            line_count=2,
            content_hash=f"hash-{idx}-{uuid4().hex[:6]}",
        )
        db.add(rf)
        if first_file is None:
            first_file = rf
    db.flush()

    if first_file is not None:
        vec = [1.0 / (768 ** 0.5)] * 768
        for idx in range(num_chunks):
            db.add(
                CodeChunk(
                    id=uuid4(),
                    repository_id=repo.id,
                    file_id=first_file.id,
                    content=f"def fn_{idx}(): pass",
                    token_count=4,
                    embedding=vec,
                    start_line=1,
                    end_line=1,
                    content_hash=f"chash-{idx}-{uuid4().hex[:6]}",
                )
            )
    db.commit()
    return repo


def test_detect_zero_chunk_synced_repositories_selects_exact_affected_rows() -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, inst = _seed_user(db)
            affected = _add_repo_with_files(
                db,
                user=user,
                inst=inst,
                name="corrupt-synced",
                sync_status=SyncStatus.SYNCED,
                num_files=2,
                num_chunks=0,
                stored_file_count=2,
                stored_chunk_count=99,  # stale denormalized chunk count must not hide it
            )
            _add_repo_with_files(
                db,
                user=user,
                inst=inst,
                name="healthy-synced",
                sync_status=SyncStatus.SYNCED,
                num_files=2,
                num_chunks=2,
                stored_file_count=2,
                stored_chunk_count=2,
            )
            _add_repo_with_files(
                db,
                user=user,
                inst=inst,
                name="empty-synced",
                sync_status=SyncStatus.SYNCED,
                num_files=0,
                num_chunks=0,
            )
            _add_repo_with_files(
                db,
                user=user,
                inst=inst,
                name="failed-repo",
                sync_status=SyncStatus.FAILED,
                num_files=1,
                num_chunks=0,
            )
            _add_repo_with_files(
                db,
                user=user,
                inst=inst,
                name="syncing-repo",
                sync_status=SyncStatus.SYNCING,
                num_files=1,
                num_chunks=0,
            )

            found = detect_zero_chunk_synced_repositories(db)
            assert len(found) == 1
            assert found[0]["repository_id"] == affected.id
            assert found[0]["actual_file_count"] == 2
            assert found[0]["actual_chunk_count"] == 0
    finally:
        engine.dispose()


def test_recovery_dry_run_mutates_zero_rows_and_cli_defaults_to_dry_run(
    monkeypatch,
    capsys,
) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, inst = _seed_user(db)
            repo = _add_repo_with_files(
                db,
                user=user,
                inst=inst,
                name="dry-run-repo",
                sync_status=SyncStatus.SYNCED,
                num_files=3,
                num_chunks=0,
                stored_file_count=0,  # stale counts
                stored_chunk_count=5,
            )
            repo_id = repo.id

            summary = run_recovery(db, execute=False)
            assert summary["mode"] == "dry_run"
            assert summary["candidates_found"] == 1
            assert summary["enqueued_count"] == 0

            # Verify 0 DB mutations in dry-run
            db.expire_all()
            reloaded = db.get(Repository, repo_id)
            assert reloaded is not None
            assert reloaded.sync_status == SyncStatus.SYNCED
            assert reloaded.file_count == 0
            assert reloaded.chunk_count == 5
            assert db.scalar(select(func.count(SyncJob.id))) == 0

        # CLI defaults to dry-run without needing Redis
        parser = build_parser()
        parsed_default = parser.parse_args([])
        assert parsed_default.execute is False

        monkeypatch.setattr("scripts.recover_zero_chunk_repos.SessionLocal", session_factory)
        exit_code = main([])
        assert exit_code == 0
        out = capsys.readouterr().out
        assert '"mode": "dry_run"' in out
        assert '"candidates_found": 1' in out
    finally:
        engine.dispose()


def test_recovery_execute_refreshes_counts_enqueues_force_is_idempotent_and_rate_bounded() -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, inst = _seed_user(db)
            r1 = _add_repo_with_files(
                db,
                user=user,
                inst=inst,
                name="broken-1",
                sync_status=SyncStatus.SYNCED,
                num_files=2,
                num_chunks=0,
                stored_file_count=0,
                stored_chunk_count=10,
            )
            r2 = _add_repo_with_files(
                db,
                user=user,
                inst=inst,
                name="broken-2",
                sync_status=SyncStatus.SYNCED,
                num_files=1,
                num_chunks=0,
            )
            r3 = _add_repo_with_files(
                db,
                user=user,
                inst=inst,
                name="broken-3",
                sync_status=SyncStatus.SYNCED,
                num_files=1,
                num_chunks=0,
            )

            redis = _RecordingRedis()
            sleep_calls: list[float] = []

            # Bounded to limit=2 with delay_seconds=0.25
            res1 = run_recovery(
                db,
                execute=True,
                limit=2,
                delay_seconds=0.25,
                queue=RedisSyncJobQueue(redis),
                sleep_fn=sleep_calls.append,
            )
            assert res1["mode"] == "execute"
            assert res1["candidates_found"] == 2
            assert res1["enqueued_count"] == 2
            assert sleep_calls == [0.25]
            assert len(redis.items) == 2

            # Verify counts were refreshed and metadata/user data preserved
            db.expire_all()
            r1_db = db.get(Repository, r1.id)
            r2_db = db.get(Repository, r2.id)
            r3_db = db.get(Repository, r3.id)
            assert r1_db is not None and r2_db is not None and r3_db is not None
            enqueued_ids = {j["repository_id"] for j in res1["enqueued_jobs"]}
            assert len(enqueued_ids) == 2
            if str(r1.id) in enqueued_ids:
                assert r1_db.file_count == 2
                assert r1_db.chunk_count == 0
            statuses = [r1_db.sync_status, r2_db.sync_status, r3_db.sync_status]
            assert statuses.count(SyncStatus.SYNCING) == 2
            assert statuses.count(SyncStatus.SYNCED) == 1
            assert db.scalar(select(func.count(RepositoryFile.id))) == 4
            assert db.scalar(select(func.count(User.id))) == 1

            # Enqueue remaining 3rd repo
            res2 = run_recovery(
                db,
                execute=True,
                delay_seconds=0.0,
                queue=RedisSyncJobQueue(redis),
            )
            assert res2["candidates_found"] == 1
            assert res2["enqueued_count"] == 1
            assert len(redis.items) == 3

            # Idempotency: running again yields 0 candidates and 0 new jobs
            res3 = run_recovery(
                db,
                execute=True,
                delay_seconds=0.0,
                queue=RedisSyncJobQueue(redis),
            )
            assert res3["candidates_found"] == 0
            assert res3["enqueued_count"] == 0
            assert len(redis.items) == 3
            assert db.scalar(select(func.count(SyncJob.id))) == 3
            assert all(j.status == SyncJobStatus.QUEUED for j in db.scalars(select(SyncJob)).all())
    finally:
        engine.dispose()


def test_recovery_execute_uses_force_and_skips_when_live_chunks_exist_on_refresh() -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, inst = _seed_user(db)
            r_stale_job = _add_repo_with_files(
                db,
                user=user,
                inst=inst,
                name="stale-active-job-repo",
                sync_status=SyncStatus.SYNCED,
                num_files=1,
                num_chunks=0,
            )
            stale_job = SyncJob(
                id=uuid4(),
                repository_id=r_stale_job.id,
                user_id=user.id,
                status=SyncJobStatus.RUNNING,
            )
            db.add(stale_job)

            r_has_chunks = _add_repo_with_files(
                db,
                user=user,
                inst=inst,
                name="already-has-chunks",
                sync_status=SyncStatus.SYNCED,
                num_files=1,
                num_chunks=2,
                stored_file_count=1,
                stored_chunk_count=0,
            )
            db.commit()

            redis = _RecordingRedis()
            res = run_recovery(
                db,
                execute=True,
                delay_seconds=0.0,
                queue=RedisSyncJobQueue(redis),
            )
            assert res["candidates_found"] == 1
            assert res["enqueued_count"] == 1

            db.expire_all()
            reloaded_stale = db.get(SyncJob, stale_job.id)
            assert reloaded_stale is not None
            assert reloaded_stale.status == SyncJobStatus.FAILED
            assert "Superseded" in (reloaded_stale.error_message or "")

            # If a repo actually has chunks, live refresh skips it cleanly even if passed
            from unittest.mock import patch

            with patch(
                "scripts.recover_zero_chunk_repos.detect_zero_chunk_synced_repositories",
                return_value=[{"repository_id": r_has_chunks.id, "user_id": user.id}],
            ):
                skip_res = run_recovery(
                    db,
                    execute=True,
                    delay_seconds=0.0,
                    queue=RedisSyncJobQueue(redis),
                )
            assert skip_res["enqueued_count"] == 0
            assert skip_res["skipped_count"] == 1
            assert skip_res["skipped_repositories"][0]["reason"] == "chunks_already_present"
            reloaded_healthy = db.get(Repository, r_has_chunks.id)
            assert reloaded_healthy is not None
            assert reloaded_healthy.chunk_count == 2
    finally:
        engine.dispose()


def test_detect_zero_chunk_synced_repositories_ignores_zero_byte_files() -> None:
    from scripts.recover_zero_chunk_repos import ZERO_CHUNK_SYNCED_REPOS_SQL

    assert "COALESCE(rf.size_bytes, 0) > 0" in ZERO_CHUNK_SYNCED_REPOS_SQL

    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, inst = _seed_user(db)
            repo_zero_only = Repository(
                id=uuid4(),
                user_id=user.id,
                installation_id=inst.id,
                github_repo_id=str(uuid4().int % 1_000_000_000),
                owner="test-org",
                name="zero-byte-only",
                default_branch="main",
                sync_status=SyncStatus.SYNCED,
                file_count=1,
                chunk_count=0,
            )
            db.add(repo_zero_only)
            db.flush()
            db.add(
                RepositoryFile(
                    id=uuid4(),
                    repository_id=repo_zero_only.id,
                    path="src/__init__.py",
                    language="python",
                    size_bytes=0,
                    line_count=0,
                    content_hash="empty-file-hash",
                )
            )
            db.commit()

            found = detect_zero_chunk_synced_repositories(db)
            assert found == []
    finally:
        engine.dispose()
