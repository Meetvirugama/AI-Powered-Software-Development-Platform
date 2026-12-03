"""Tests for Phase 7 safe Gemini-to-Jina vector reset SQL and Python CLI tooling."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from ai.embeddings.client import l2_normalize_vector
from app.core.database import Base
from app.models.code_chunk import CodeChunk
from app.models.code_symbol import CodeSymbol
from app.models.github_installation import GitHubInstallation
from app.models.memory_entry import MemoryEntry, MemoryStatus, MemoryType
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.models.sync_job import SyncJob, SyncJobStatus
from app.models.user import User
from scripts import reset_and_reindex_jina as reset_cli


def _make_sqlite_db():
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


def _vec(val: float = 0.25, dims: int = 768) -> list[float]:
    return l2_normalize_vector([val] * dims)


def _seed_sample_state(db: Session, *, with_active_job: bool = False) -> dict:
    user = User(
        id=uuid4(),
        github_id=f"gh-{uuid4().hex[:8]}",
        login="reset-tester",
        email="reset@example.com",
    )
    inst = GitHubInstallation(
        id=uuid4(),
        user_id=user.id,
        installation_id="987654",
        account_login="test-org",
        permissions={"contents": "read"},
    )
    repo = Repository(
        id=uuid4(),
        user_id=user.id,
        installation_id=inst.id,
        github_repo_id="123456",
        owner="test-org",
        name="sample-repo",
        default_branch="main",
        sync_status=SyncStatus.SYNCED,
        last_indexed_commit_sha="a" * 40,
        active_commit_sha="a" * 40,
        active_index_generation="gen_4",
        chunk_count=1,
        file_count=1,
        symbol_count=1,
    )
    rfile = RepositoryFile(
        id=uuid4(),
        repository_id=repo.id,
        path="src/app.py",
        language="python",
        content_hash="h1",
        size_bytes=50,
        line_count=5,
    )
    sym = CodeSymbol(
        id=uuid4(),
        repository_id=repo.id,
        file_id=rfile.id,
        name="run_app",
        kind="function",
        start_line=1,
        end_line=4,
    )
    chunk = CodeChunk(
        id=uuid4(),
        repository_id=repo.id,
        file_id=rfile.id,
        symbol_id=sym.id,
        content="def run_app():\n    return 42\n",
        token_count=8,
        embedding=_vec(0.5),
        start_line=1,
        end_line=2,
        content_hash="ch1",
        chunk_metadata={
            "embedding_model": "gemini-embedding-001",
            "embedding_profile_version": "v2",
            "embedding_dim": 768,
        },
    )
    mem = MemoryEntry(
        id=uuid4(),
        repository_id=repo.id,
        type_=MemoryType.rule,
        content="Always use Jina embeddings for code vectors.",
        source="user",
        status=MemoryStatus.active,
        embedding=_vec(0.3),
    )
    db.add_all([user, inst, repo, rfile, sym, chunk, mem])
    if with_active_job:
        db.add(
            SyncJob(
                id=uuid4(),
                repository_id=repo.id,
                user_id=user.id,
                status=SyncJobStatus.RUNNING,
            )
        )
    db.commit()
    return {
        "user": user,
        "inst": inst,
        "repo": repo,
        "file": rfile,
        "symbol": sym,
        "chunk": chunk,
        "memory": mem,
    }


class _FakeScanRedis:
    def __init__(self, initial: dict[str, str]) -> None:
        self.data = dict(initial)
        self.flush_called = False
        self.queue_items: list[tuple[str, str]] = []

    def scan_iter(self, match: str | None = None, count: int = 200):
        import fnmatch

        for key in list(self.data.keys()):
            if match is None or fnmatch.fnmatch(key, match):
                yield key

    def delete(self, *keys: str) -> int:
        deleted = 0
        for k in keys:
            if k in self.data:
                del self.data[k]
                deleted += 1
        return deleted

    def rpush(self, queue_name: str, payload: str) -> int:
        self.queue_items.append((queue_name, payload))
        return len(self.queue_items)

    def flushdb(self) -> None:
        self.flush_called = True
        raise AssertionError("FLUSHDB must never be called!")

    def flushall(self) -> None:
        self.flush_called = True
        raise AssertionError("FLUSHALL must never be called!")


def test_reset_db_safety_guards_and_preservation() -> None:
    engine, SessionMaker = _make_sqlite_db()
    try:
        with SessionMaker() as db:
            seeded = _seed_sample_state(db, with_active_job=True)

            # 1. Refuses without --confirm-destructive
            with pytest.raises(ValueError, match="--confirm-destructive"):
                reset_cli.reset_database_embeddings(db, confirm_destructive=False)

            # 2. Refuses while QUEUED/RUNNING sync_jobs exist unless --force
            with pytest.raises(RuntimeError, match="QUEUED/RUNNING sync jobs"):
                reset_cli.reset_database_embeddings(db, confirm_destructive=True, force=False)

            # 3. With --confirm-destructive and --force, clears chunks + memory vectors + repo markers
            summary = reset_cli.reset_database_embeddings(db, confirm_destructive=True, force=True)
            assert summary["deleted_code_chunks"] == 1
            assert summary["cleared_memory_embeddings"] == 1
            assert summary["reset_repositories"] == 1
            assert summary["after"]["code_chunks_total"] == 0
            assert summary["after"]["memory_entries_with_embedding"] == 0
            assert summary["after"]["repositories_not_synced"] == 1
            assert summary["after"]["users_total"] == 1
            assert summary["after"]["github_installations_total"] == 1

            # Verify memory text/metadata, files, symbols, repo registration preserved
            mem = db.get(MemoryEntry, seeded["memory"].id)
            assert mem is not None
            assert mem.content == "Always use Jina embeddings for code vectors."
            assert mem.embedding is None

            repo = db.get(Repository, seeded["repo"].id)
            assert repo is not None
            assert repo.owner == "test-org"
            assert repo.name == "sample-repo"
            assert repo.sync_status == SyncStatus.NOT_SYNCED
            assert repo.last_indexed_commit_sha is None
            assert repo.active_commit_sha is None
            assert repo.active_index_generation == "gen_0"
            assert repo.chunk_count == 0
            assert db.get(RepositoryFile, seeded["file"].id) is not None
            assert db.get(CodeSymbol, seeded["symbol"].id) is not None
    finally:
        engine.dispose()


def test_selective_redis_scan_cleanup_never_flushes_and_preserves_non_embedding_keys() -> None:
    fake_redis = _FakeScanRedis(
        {
            "emb:jina:v2:abc": "[0.1, 0.2]",
            "retrieval:v1:repo1:q1": "cached",
            "retrieval:v2:repo1:q2": "cached",
            "retrieval:index_version:repo1": "gen_2",
            "lock:retrieval:repo1": "1",
            "rate_limit:embeddings:gemini:window": "12",
            "jwt:blocklist:token_1": "1",
            "oauth:state:xyz": "valid",
            "worker:heartbeat:sync-worker-1": "alive",
            "sync_lock:repo:abc": "owner",
        }
    )

    dry = reset_cli.clear_embedding_redis_caches(
        fake_redis, confirm_destructive=False, dry_run=True
    )
    assert dry["matched_keys"] == 6
    assert len(fake_redis.data) == 10

    with pytest.raises(ValueError, match="--confirm-destructive"):
        reset_cli.clear_embedding_redis_caches(fake_redis, confirm_destructive=False)

    res = reset_cli.clear_embedding_redis_caches(fake_redis, confirm_destructive=True)
    assert res["deleted_keys"] == 6
    assert fake_redis.flush_called is False
    assert set(fake_redis.data.keys()) == {
        "jwt:blocklist:token_1",
        "oauth:state:xyz",
        "worker:heartbeat:sync-worker-1",
        "sync_lock:repo:abc",
    }


def test_enqueue_reindex_and_verify_jina_index_state() -> None:
    engine, SessionMaker = _make_sqlite_db()
    try:
        with SessionMaker() as db:
            seeded = _seed_sample_state(db)
            repo = seeded["repo"]

            # Initially fails verification because seeded chunk is legacy Gemini v2
            pre_verify = reset_cli.verify_jina_index_state(db)
            assert pre_verify["passed"] is False
            assert pre_verify["counts"]["legacy_profile_chunks"] == 1
            assert pre_verify["counts"]["non_jina_model_chunks"] == 1

            # Enqueue forced re-index
            fake_redis = _FakeScanRedis({})
            reset_cli.reset_database_embeddings(db, confirm_destructive=True)
            enq = reset_cli.enqueue_full_jina_reindex(
                db, redis_client=fake_redis, delay_seconds=0.0
            )
            assert enq["enqueued_count"] == 1
            assert enq["failed_count"] == 0
            assert len(fake_redis.queue_items) == 1
            _, payload_str = fake_redis.queue_items[0]
            payload = json.loads(payload_str)
            assert payload["force"] is True
            assert payload["repository_id"] == str(repo.id)

            # Simulate rebuilt Jina 768-dim chunk
            rebuilt = CodeChunk(
                id=uuid4(),
                repository_id=repo.id,
                file_id=seeded["file"].id,
                symbol_id=seeded["symbol"].id,
                content="def run_app():\n    return 42\n",
                token_count=8,
                embedding=_vec(0.42),
                start_line=1,
                end_line=2,
                content_hash="ch_jina",
                chunk_metadata={
                    "embedding_model": "jina-embeddings-v2-base-code",
                    "embedding_profile_version": "jina-code-v1",
                    "embedding_dim": 768,
                },
            )
            db.add(rebuilt)
            db.commit()

            post_verify = reset_cli.verify_jina_index_state(db)
            assert post_verify["passed"] is True
            assert post_verify["counts"]["total_code_chunks"] == 1
            assert post_verify["counts"]["legacy_profile_chunks"] == 0
            assert post_verify["counts"]["non_jina_model_chunks"] == 0
            assert post_verify["counts"]["bad_dimension_chunks"] == 0

            # Also verify live_embed_check hook works through factory
            with patch(
                "ai.embeddings.factory.create_embedding_service",
                side_effect=lambda **kw: _FakeLiveSvc(),
            ):
                live_verify = reset_cli.verify_jina_index_state(db, live_embed_check=True)
            assert live_verify["passed"] is True
            assert live_verify["live_embed_check"]["model"] == "jina-embeddings-v2-base-code"
            assert live_verify["live_embed_check"]["doc_dimensions"] == 768
            assert live_verify["live_embed_check"]["query_dimensions"] == 768
    finally:
        engine.dispose()


class _FakeLiveSvc:
    def __init__(self) -> None:
        self.profile_version = "jina-code-v1"
        self.provider = type(
            "_Prov",
            (),
            {"provider_name": "jina", "model_name": "jina-embeddings-v2-base-code"},
        )()

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [_vec(0.3)]

    async def embed_query(self, text: str) -> list[float]:
        return _vec(0.4)

    async def aclose(self) -> None:
        return None


def test_reset_sql_script_contains_required_safety_and_targets() -> None:
    sql_path = Path(__file__).resolve().parents[1] / "scripts" / "reset_gemini_embeddings.sql"
    text = sql_path.read_text(encoding="utf-8")
    assert "BEGIN;" in text and "COMMIT;" in text and "ROLLBACK" in text
    assert "DELETE FROM code_chunks;" in text
    assert "UPDATE memory_entries" in text
    assert "SET embedding = NULL" in text
    assert "last_indexed_commit_sha = NULL" in text
    assert "active_commit_sha = NULL" in text
    assert "jina-code-v1" in text
    assert "jina-embeddings-v2-base-code" in text
    assert "FLUSHALL" not in text.replace("NEVER USE FLUSHDB / FLUSHALL", "")
