"""Targeted regression tests for issues identified during skeptical review."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from ai.agent.schemas import AgentToolContext
from ai.agent.tools.read_file_range import run_read_file_range
from ai.pipeline import RAGPipeline
from app.api.v1.health import _collect_worker_heartbeat_keys
from app.core.config import Settings
from app.core.database import Base
from app.models.code_chunk import CodeChunk
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.models.sync_job import SyncJob, SyncJobStage, SyncJobStatus
from app.models.user import User
from app.repositories.repository_repository import RepositoryRepository
from app.services import sync_worker
from app.services.repository_sync import RedisSyncJobQueue, RepositorySyncService


def _make_sqlite_session_factory():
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
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, autoflush=False, autocommit=False)


def _seed_entities(db, *, sync_status: SyncStatus = SyncStatus.NOT_SYNCED, last_sha: str | None = None):
    uid = uuid.uuid4().hex[:8]
    user = User(
        id=uuid.uuid4(),
        github_id=f"gh_{uid}",
        login=f"user_{uid}",
        email=f"user_{uid}@example.com",
    )
    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id=str(uuid.uuid4().int % 10_000_000),
        account_login=user.login,
    )
    repo = Repository(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id=inst.id,
        github_repo_id=f"repo_{uid}",
        owner=user.login,
        name=f"repo-{uid}",
        default_branch="main",
        sync_status=sync_status,
        last_indexed_commit_sha=last_sha,
    )
    db.add_all([user, inst, repo])
    db.commit()
    return user, inst, repo


class _FakeAsyncRedis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}
        self.published: list[tuple[str, str]] = []

    async def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None) -> bool:
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def delete(self, *keys: str) -> int:
        deleted = 0
        for k in keys:
            if k in self.kv:
                del self.kv[k]
                deleted += 1
        return deleted

    async def expire(self, key: str, ttl: int) -> bool:
        return key in self.kv

    async def eval(self, script: str, numkeys: int, *keys_and_args: str) -> int:
        key = keys_and_args[0]
        owner = keys_and_args[1]
        if "del" in script:
            if self.kv.get(key) == owner:
                del self.kv[key]
                return 1
            return 0
        return 1 if self.kv.get(key) == owner else 0

    async def rpush(self, name: str, value: str) -> int:
        self.lists.setdefault(name, []).append(value)
        return len(self.lists[name])

    async def lpush(self, name: str, value: str) -> int:
        self.lists.setdefault(name, []).insert(0, value)
        return len(self.lists[name])

    async def lrange(self, name: str, start: int, end: int) -> list[str]:
        items = self.lists.get(name, [])
        if end == -1:
            return list(items[start:])
        return list(items[start : end + 1])

    async def lrem(self, name: str, count: int, value: str) -> int:
        items = self.lists.get(name, [])
        val_str = value.decode("utf-8") if isinstance(value, bytes) else str(value)
        removed = 0
        kept: list[str] = []
        for item in items:
            if item == val_str and (count == 0 or removed < abs(count)):
                removed += 1
            else:
                kept.append(item)
        self.lists[name] = kept
        return removed

    async def blmove(
        self,
        source: str,
        destination: str,
        timeout: int = 1,
        src_dir: str = "RIGHT",
        dst_dir: str = "LEFT",
    ) -> str | None:
        src = self.lists.get(source, [])
        if not src:
            await asyncio.sleep(0.02)
            return None
        item = src.pop(0) if src_dir == "LEFT" else src.pop()
        dst = self.lists.setdefault(destination, [])
        if dst_dir == "LEFT":
            dst.insert(0, item)
        else:
            dst.append(item)
        return item

    async def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return 1


@pytest.mark.asyncio
async def test_superseded_running_job_never_overwrites_newer_job_on_completion_or_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, _, repo = _seed_entities(db, sync_status=SyncStatus.SYNCING, last_sha="old-sha")
            job1 = SyncJob(repository_id=repo.id, user_id=user.id, status=SyncJobStatus.QUEUED)
            db.add(job1)
            db.commit()
            user_id, repo_id, job1_id = user.id, repo.id, job1.id

        monkeypatch.setattr(sync_worker, "SessionLocal", session_factory)

        # Case A: Job 1 completes after being superseded mid-run by Job 2
        clone_dir = tmp_path / "cloned"
        clone_dir.mkdir()
        (clone_dir / "app.py").write_text("def ok():\n    return 1\n", encoding="utf-8")

        job2_ids: list[uuid.UUID] = []

        async def _clone_and_supersede(*args, **kwargs):
            with session_factory() as sup_db:
                j1 = sup_db.get(SyncJob, job1_id)
                r = sup_db.get(Repository, repo_id)
                j2 = SyncJob(repository_id=repo_id, user_id=user_id, status=SyncJobStatus.QUEUED)
                sup_db.add(j2)
                j1.status = SyncJobStatus.FAILED
                j1.stage = SyncJobStage.FAILED.value
                j1.error_message = "Superseded by newer sync."
                r.sync_status = SyncStatus.SYNCING
                sup_db.commit()
                job2_ids.append(j2.id)
            return str(clone_dir)

        fake_gh = MagicMock()
        fake_gh.get_branch_head_sha = AsyncMock(return_value="sha-new")
        fake_gh.clone_repository = AsyncMock(side_effect=_clone_and_supersede)
        fake_gh.cleanup_clone = MagicMock()

        monkeypatch.setattr("app.services.sync_worker.FileWalker", MagicMock(return_value=MagicMock(walk=MagicMock(return_value=[]))))
        monkeypatch.setattr(
            "app.services.sync_worker.IncrementalIndexer",
            MagicMock(
                return_value=MagicMock(
                    index_repository=AsyncMock(
                        return_value=SimpleNamespace(
                            stats=SimpleNamespace(to_dict=lambda: {"indexed": 0, "skipped": 0, "errors": 0}),
                            timings_ms={},
                            embedding_metrics={},
                        )
                    )
                )
            ),
        )

        res_a = await sync_worker.process_sync_job(
            job_id=job1_id,
            repository_id=repo_id,
            user_id=user_id,
            github_service=fake_gh,
            worker_id="w-sup-a",
            redis_client=_FakeAsyncRedis(),
        )
        assert res_a is True
        with session_factory() as db:
            j1_after = db.get(SyncJob, job1_id)
            j2_after = db.get(SyncJob, job2_ids[0])
            repo_after = db.get(Repository, repo_id)
            assert j1_after.status == SyncJobStatus.FAILED
            assert "Superseded" in (j1_after.error_message or "")
            assert j2_after.status == SyncJobStatus.QUEUED
            assert repo_after.sync_status == SyncStatus.SYNCING

        # Case B: Job 3 fails with exception after being superseded by Job 4
        with session_factory() as db:
            j3 = SyncJob(repository_id=repo_id, user_id=user_id, status=SyncJobStatus.QUEUED)
            db.add(j3)
            db.commit()
            job3_id = j3.id

        job4_ids: list[uuid.UUID] = []

        async def _clone_fail_after_supersede(*args, **kwargs):
            with session_factory() as sup_db:
                j3_db = sup_db.get(SyncJob, job3_id)
                r = sup_db.get(Repository, repo_id)
                j4 = SyncJob(repository_id=repo_id, user_id=user_id, status=SyncJobStatus.QUEUED)
                sup_db.add(j4)
                j3_db.status = SyncJobStatus.FAILED
                j3_db.stage = SyncJobStage.FAILED.value
                j3_db.error_message = "Superseded by newer sync."
                r.sync_status = SyncStatus.SYNCING
                sup_db.commit()
                job4_ids.append(j4.id)
            raise RuntimeError("transient network error")

        fake_gh.clone_repository = AsyncMock(side_effect=_clone_fail_after_supersede)
        res_b = await sync_worker.process_sync_job(
            job_id=job3_id,
            repository_id=repo_id,
            user_id=user_id,
            github_service=fake_gh,
            worker_id="w-sup-b",
            redis_client=_FakeAsyncRedis(),
        )
        # Returned True so loop acks cleanly without retrying a superseded job
        assert res_b is True
        with session_factory() as db:
            j3_after = db.get(SyncJob, job3_id)
            j4_after = db.get(SyncJob, job4_ids[0])
            repo_after = db.get(Repository, repo_id)
            assert j3_after.status == SyncJobStatus.FAILED
            assert "Superseded" in (j3_after.error_message or "")
            assert j4_after.status == SyncJobStatus.QUEUED
            assert repo_after.sync_status == SyncStatus.SYNCING
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_cancelled_error_before_step4_claim_clears_syncing_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, _, repo = _seed_entities(db, sync_status=SyncStatus.SYNCING)
            job = SyncJob(repository_id=repo.id, user_id=user.id, status=SyncJobStatus.QUEUED)
            db.add(job)
            db.commit()
            user_id, repo_id, job_id = user.id, repo.id, job.id

        monkeypatch.setattr(sync_worker, "SessionLocal", session_factory)

        class _CancelOnLockRedis(_FakeAsyncRedis):
            async def set(self, key: str, value: str, *, nx: bool = False, ex: int | None = None) -> bool:
                if key.startswith("sync_lock:repo:"):
                    raise asyncio.CancelledError()
                return await super().set(key, value, nx=nx, ex=ex)

        with pytest.raises(asyncio.CancelledError):
            await sync_worker.process_sync_job(
                job_id=job_id,
                repository_id=repo_id,
                user_id=user_id,
                github_service=MagicMock(),
                attempt_count=1,
                redis_client=_CancelOnLockRedis(),
            )

        with session_factory() as db:
            refreshed_job = db.get(SyncJob, job_id)
            refreshed_repo = db.get(Repository, repo_id)
            assert refreshed_job.status == SyncJobStatus.QUEUED
            assert refreshed_repo.sync_status == SyncStatus.NOT_SYNCED
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_force_flag_propagates_and_startup_recovers_processing_leases_before_dedupe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, _, repo = _seed_entities(db, sync_status=SyncStatus.SYNCED, last_sha="sha-same")
            sync_redis = MagicMock()
            enqueued_payloads: list[str] = []
            sync_redis.rpush = MagicMock(side_effect=lambda q, p: enqueued_payloads.append(p) or 1)
            svc = RepositorySyncService(RepositoryRepository(db), RedisSyncJobQueue(sync_redis))
            job = svc.request_sync(repo.id, user.id, force=True, target_commit_sha="sha-same")
            job_id, repo_id, user_id = job.id, repo.id, user.id

            # Queue payload preserves force=True
            assert len(enqueued_payloads) == 1
            decoded = json.loads(enqueued_payloads[0])
            assert decoded["force"] is True
            assert decoded["target_commit_sha"] == "sha-same"
            assert job.stats == {"force": True}

            # Also seed an expired processing item to verify startup lease recovery order
            stale_job = SyncJob(
                repository_id=repo.id,
                user_id=user.id,
                status=SyncJobStatus.RUNNING,
                stage=SyncJobStage.CLONING.value,
            )
            db.add(stale_job)
            db.commit()
            stale_job_id = stale_job.id

        monkeypatch.setattr(sync_worker, "SessionLocal", session_factory)
        short_settings = Settings(
            _env_file=None,
            app_env="testing",
            sync_worker_heartbeat_interval_seconds=1,
            sync_worker_lease_ttl_seconds=3,
            sync_job_timeout_seconds=600,
        )
        monkeypatch.setattr(sync_worker, "get_settings", lambda: short_settings)

        async_redis = _FakeAsyncRedis()
        await async_redis.rpush(
            "sync_jobs:processing",
            json.dumps(
                {
                    "job_id": str(stale_job_id),
                    "repository_id": str(repo_id),
                    "user_id": str(user_id),
                    "attempt_count": 1,
                    "claimed_at": time.time() - 5.0,
                }
            ),
        )
        monkeypatch.setattr(sync_worker, "get_redis_async", AsyncMock(return_value=async_redis))
        seen_calls: list[dict] = []

        async def _capture_proc(**kwargs):
            seen_calls.append(kwargs)
            return True

        monkeypatch.setattr(sync_worker, "process_sync_job", AsyncMock(side_effect=_capture_proc))

        stop_event = asyncio.Event()
        worker_task = asyncio.create_task(
            sync_worker.sync_worker_loop(
                app_or_service=MagicMock(),
                worker_id="force-startup-tester",
                stop_event=stop_event,
            )
        )
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and len(seen_calls) < 2:
            await asyncio.sleep(0.05)

        stop_event.set()
        await asyncio.wait_for(worker_task, timeout=2.0)

        by_job = {c["job_id"]: c for c in seen_calls}
        assert job_id in by_job
        assert by_job[job_id]["force"] is True
        assert by_job[job_id]["target_commit_sha"] == "sha-same"
        assert stale_job_id in by_job
        assert by_job[stale_job_id]["attempt_count"] == 2
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_agent_read_file_range_falls_back_when_chunks_have_gap() -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            user, _, repo = _seed_entities(db, sync_status=SyncStatus.SYNCED, last_sha="c" * 40)
            rf = RepositoryFile(
                id=uuid.uuid4(),
                repository_id=repo.id,
                path="src/gapped_tool.py",
                language="python",
                size_bytes=120,
                line_count=10,
                content_hash="tool-gap-hash",
            )
            db.add(rf)
            db.flush()
            vec = [1.0 / (768 ** 0.5)] * 768
            db.add_all(
                [
                    CodeChunk(
                        id=uuid.uuid4(),
                        repository_id=repo.id,
                        file_id=rf.id,
                        content="l1\nl2",
                        token_count=4,
                        embedding=vec,
                        start_line=1,
                        end_line=2,
                        content_hash="tg1",
                    ),
                    CodeChunk(
                        id=uuid.uuid4(),
                        repository_id=repo.id,
                        file_id=rf.id,
                        content="l9\nl10",
                        token_count=4,
                        embedding=vec,
                        start_line=9,
                        end_line=10,
                        content_hash="tg2",
                    ),
                ]
            )
            db.commit()

            import base64

            gh_lines = "\n".join(f"line {i}" for i in range(1, 11)).encode("utf-8")
            ctx = AgentToolContext(
                repository_id=repo.id,
                user_id=user.id,
                db_session=db,
            )
            monkeypatch_mod = pytest.MonkeyPatch()
            try:
                monkeypatch_mod.setattr(
                    "app.integrations.github.source_service.GitHubClient.get_installation_token",
                    AsyncMock(return_value="test-installation-token"),
                )
                monkeypatch_mod.setattr(
                    "app.integrations.github.source_service.GitHubClient.get_file_content",
                    AsyncMock(
                        return_value={
                            "type": "file",
                            "content": base64.b64encode(gh_lines).decode("ascii"),
                            "encoding": "base64",
                            "size": len(gh_lines),
                            "sha": "c" * 40,
                        }
                    ),
                )
                res = await run_read_file_range(
                    "call-gap-1",
                    {"file_path": "src/gapped_tool.py", "start_line": 1, "end_line": 10},
                    ctx,
                )
            finally:
                monkeypatch_mod.undo()
            assert res.is_error is False
            assert res.result["source_provenance"] == "github_fallback"
            assert "line 5" in res.result["content"]
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_rag_pipeline_supports_sync_sessionmaker_for_files_and_repo_state() -> None:
    engine, session_factory = _make_sqlite_session_factory()
    try:
        with session_factory() as db:
            _, _, repo = _seed_entities(db, sync_status=SyncStatus.SYNCED, last_sha="abc123")
            db.add(
                RepositoryFile(
                    id=uuid.uuid4(),
                    repository_id=repo.id,
                    path="src/sample.py",
                    language="python",
                    size_bytes=20,
                    line_count=2,
                    content_hash="sample-h",
                )
            )
            db.commit()
            repo_id = repo.id

        pipeline = RAGPipeline.__new__(RAGPipeline)
        pipeline._db_session = session_factory
        pipeline.db_session = session_factory
        pipeline.grounding_validator = None

        files = await pipeline._get_repository_files(repo_id)
        assert [f.path for f in files] == ["src/sample.py"]

        state = await pipeline._inspect_repository_indexing_state(repo_id)
        assert state["sync_status"] == "SYNCED"
    finally:
        engine.dispose()


def test_health_collect_worker_heartbeat_keys_falls_back_on_scan_iter_error() -> None:
    class _BrokenScanRedis:
        def scan_iter(self, match: str = "", count: int = 100):
            raise RuntimeError("SCAN disabled")

        def keys(self, pattern: str):
            return ["worker:heartbeat:w1"]

    assert _collect_worker_heartbeat_keys(_BrokenScanRedis()) == ["worker:heartbeat:w1"]


def test_detect_bugs_static_only_succeeds_without_bug_detection_service(
    client,
    db_session,
    test_user: User,
    auth_headers: dict[str, str],
) -> None:
    """Static-only bug scans (include_ai=False) must work even when bug_detection_service is unconfigured."""
    from app.main import app

    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=test_user.id,
        installation_id=str(uuid.uuid4().int % 10_000_000),
        account_login=test_user.login,
    )
    repo = Repository(
        id=uuid.uuid4(),
        user_id=test_user.id,
        installation_id=inst.id,
        github_repo_id=f"repo_{uuid.uuid4().hex[:8]}",
        owner=test_user.login,
        name=f"repo-static-{uuid.uuid4().hex[:6]}",
        default_branch="main",
        sync_status=SyncStatus.SYNCED,
    )
    db_session.add_all([inst, repo])
    db_session.flush()

    repo_file = RepositoryFile(
        id=uuid.uuid4(),
        repository_id=repo.id,
        path="src/static_only.py",
        language="Python",
        size_bytes=40,
        line_count=2,
        content_hash="static-only-h",
    )
    db_session.add(repo_file)
    db_session.flush()
    vec = [1.0 / (768 ** 0.5)] * 768
    db_session.add(
        CodeChunk(
            id=uuid.uuid4(),
            repository_id=repo.id,
            file_id=repo_file.id,
            content="def compute(x):\n    return x + 1",
            token_count=8,
            embedding=vec,
            start_line=1,
            end_line=2,
            content_hash="static-only-chunk",
        )
    )
    db_session.commit()

    prev_svc = getattr(app.state, "bug_detection_service", None)
    app.state.bug_detection_service = None
    try:
        resp = client.post(
            f"/api/v1/repositories/{repo.id}/detect-bugs",
            json={
                "target": {"type": "file", "path": "src/static_only.py"},
                "include_ai": False,
                "include_static": True,
                "scan_mode": "change",
                "changed_files": ["src/static_only.py"],
            },
            headers=auth_headers,
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] in ("COMPLETED", "INSUFFICIENT_CONTEXT")
        assert "BuiltinStaticBugScanner" in (body.get("analyzers_run") or [])
        assert "ChangeRiskAnalyzer" in (body.get("analyzers_run") or [])

        stream_resp = client.post(
            f"/api/v1/repositories/{repo.id}/detect-bugs/stream",
            json={
                "target": {"type": "file", "path": "src/static_only.py"},
                "include_ai": False,
                "include_static": True,
            },
            headers=auth_headers,
        )
        assert stream_resp.status_code == 200, stream_resp.text
        assert "event: done" in stream_resp.text
    finally:
        app.state.bug_detection_service = prev_svc


def test_pg_single_connection_vs_custom_engine_session_resolution(monkeypatch) -> None:
    """Single-connection PG Sessions stay inline; custom PG Engines get matching sessionmaker."""
    from sqlalchemy.engine import Connection, Engine

    from ai.agent import db as agent_db
    from app.services import source_resolver

    pg_dialect = SimpleNamespace(name="postgresql")
    mock_conn = MagicMock(spec=Connection)
    mock_conn.dialect = pg_dialect
    single_conn_session = SimpleNamespace(bind=mock_conn, execute=MagicMock())

    assert agent_db.should_use_inline_session(single_conn_session) is True
    assert source_resolver._should_use_caller_session(single_conn_session) is True

    fake_pg_engine = MagicMock(spec=Engine)
    fake_pg_engine.dialect = pg_dialect
    custom_engine_session = SimpleNamespace(bind=fake_pg_engine, execute=MagicMock())

    assert agent_db.should_use_inline_session(custom_engine_session) is False
    assert source_resolver._should_use_caller_session(custom_engine_session) is False

    factory = source_resolver._session_factory_for_db(custom_engine_session)
    assert getattr(factory, "kw", {}).get("bind") is fake_pg_engine

    sentinel_factory = MagicMock(name="override_factory")
    monkeypatch.setattr(source_resolver, "SessionLocal", sentinel_factory)
    assert source_resolver._session_factory_for_db(custom_engine_session) is sentinel_factory
