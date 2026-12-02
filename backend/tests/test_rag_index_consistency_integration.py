"""Real PostgreSQL + pgvector + Redis Integration Tests for RAG Index & Cache Consistency.

Run explicitly against live services (`pytest -m integration backend/tests/test_rag_index_consistency_integration.py`).
Never silently skips when PostgreSQL/pgvector or Redis are unavailable.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from ai.embeddings.client import EmbeddingProfile
from ai.llm.schemas import LLMResponse
from ai.pipeline import RAGPipeline
from ai.retrieval.base import CodeChunk, RepositoryIndexUnavailableError
from ai.retrieval.cache import InMemoryRetrievalCache, RetrievalResultCache, TwoLevelRetrievalCache
from ai.retrieval.cache_keys import DB_GUARDED_CACHE_SCOPE, build_retrieval_cache_key
from ai.retrieval.hybrid import HybridRetriever
from ai.retrieval.index_state import (
    load_repository_index_state,
    make_db_state_reader,
)
from ai.retrieval.lexical import LexicalRetriever
from app.core.errors import APIError
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.user import User
from indexer.incremental import IncrementalIndexer, IndexingError, ReembeddingMigrationManager
from scanner.walker import FileWalker

pytestmark = pytest.mark.integration


def _require_pg_and_redis_urls() -> tuple[str, str]:
    db_url = (os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL") or "").strip()
    redis_url = (os.environ.get("REDIS_URL") or "redis://localhost:6379/0").strip()
    if not db_url or "postgres" not in db_url.lower():
        pytest.fail(
            "PostgreSQL TEST_DATABASE_URL/DATABASE_URL is required for @pytest.mark.integration "
            "RAG consistency tests."
        )

    try:
        eng = create_engine(db_url)
        with eng.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            conn.execute(text("SELECT 1"))
        eng.dispose()
    except Exception as exc:
        pytest.fail(f"PostgreSQL + pgvector unavailable for integration tests ({db_url}): {exc}")

    try:
        import redis

        r = redis.Redis.from_url(redis_url, socket_connect_timeout=2)
        if not r.ping():
            pytest.fail(f"Redis ping returned False at {redis_url}")
    except Exception as exc:
        pytest.fail(f"Redis unavailable for integration tests ({redis_url}): {exc}")

    return db_url, redis_url


def _to_async_pg_url(sync_url: str) -> str:
    if "+psycopg" in sync_url:
        return sync_url
    if sync_url.startswith("postgresql://"):
        return sync_url.replace("postgresql://", "postgresql+psycopg://", 1)
    return sync_url


class _DeterministicEmbedder:
    def __init__(self, fail_on_substring: str | None = None) -> None:
        self.fail_on_substring = fail_on_substring
        self.calls: list[list[str]] = []
        self.provider_name = "gemini"
        self.model_name = "models/gemini-embedding-001"
        self.dimensions = 768
        self.profile_version = "v2"
        self.profile = EmbeddingProfile.v2_gemini(dimensions=768)

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.fail_on_substring and any(self.fail_on_substring in t for t in texts):
            raise RuntimeError(f"Simulated embedding failure on '{self.fail_on_substring}'")
        return [[0.6, 0.8] + [0.0] * 766 for _ in texts]

    async def embed_query(self, query: str) -> list[float]:
        return [0.6, 0.8] + [0.0] * 766


def _seed_pg_repo(sync_engine: Any) -> tuple[UUID, UUID, UUID]:
    Session = sessionmaker(bind=sync_engine)
    uid, iid, rid = uuid4(), uuid4(), uuid4()
    with Session() as db:
        db.add(User(id=uid, github_id=f"gh_{uid.hex[:8]}", login=f"u_{uid.hex[:6]}", email="it@example.com"))
        db.flush()
        db.add(
            GitHubInstallation(
                id=iid,
                user_id=uid,
                installation_id=str(uuid4().int % 1_000_000_000),
                account_login="it_org",
                permissions={"contents": "read"},
            )
        )
        db.flush()
        db.add(
            Repository(
                id=rid,
                user_id=uid,
                installation_id=iid,
                github_repo_id=str(uuid4().int % 1_000_000_000),
                owner="it_org",
                name=f"it_repo_{rid.hex[:6]}",
                default_branch="main",
                sync_status=SyncStatus.NOT_SYNCED,
                active_index_generation=None,
            )
        )
        db.commit()
    return uid, iid, rid


def _cleanup_pg_repo(sync_engine: Any, uid: UUID, iid: UUID, rid: UUID) -> None:
    Session = sessionmaker(bind=sync_engine)
    with Session() as db:
        db.execute(text("DELETE FROM code_chunks WHERE repository_id = :rid"), {"rid": rid})
        db.execute(text("DELETE FROM symbol_edges WHERE repository_id = :rid"), {"rid": rid})
        db.execute(text("DELETE FROM code_symbols WHERE repository_id = :rid"), {"rid": rid})
        db.execute(text("DELETE FROM repository_files WHERE repository_id = :rid"), {"rid": rid})
        db.execute(text("DELETE FROM repositories WHERE id = :rid"), {"rid": rid})
        db.execute(text("DELETE FROM github_installations WHERE id = :iid"), {"iid": iid})
        db.execute(text("DELETE FROM users WHERE id = :uid"), {"uid": uid})
        db.commit()


@pytest.mark.asyncio
async def test_pg_cross_connection_partial_failure_retry_and_cache_outages(tmp_path: Path) -> None:
    """Real PG + Redis: cross-connection batch barrier, partial failure -> retry reuse, L1 outage & PG fail-closed."""
    sync_url, redis_url = _require_pg_and_redis_urls()
    from redis.asyncio import Redis as AsyncRedis

    sync_engine = create_engine(sync_url)
    async_engine = create_async_engine(_to_async_pg_url(sync_url))
    reader_factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    writer_factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    redis_client = AsyncRedis.from_url(redis_url, decode_responses=True)

    uid, iid, rid = _seed_pg_repo(sync_engine)
    try:
        repo_dir = tmp_path / "pg_repo"
        repo_dir.mkdir(parents=True)
        (repo_dir / "a_good.py").write_text("def compute_alpha():\n    return 111\n", encoding="utf-8")
        (repo_dir / "b_bad.py").write_text("def compute_beta():\n    return 222\n", encoding="utf-8")
        scanned = sorted(FileWalker().walk(str(repo_dir)), key=lambda f: f.path)

        # 1. Warm G1 cleanly on first file only
        indexer_ok = IncrementalIndexer(
            db_session=writer_factory,
            embedding_service=_DeterministicEmbedder(),
            file_batch_size=1,
        )
        await indexer_ok.sync(
            repository_id=rid,
            scanned_files=scanned[:1],
            root_path=str(repo_dir),
            source_revision="sha_g1",
        )
        g1_state = await load_repository_index_state(reader_factory, rid)
        assert g1_state.is_ready and g1_state.active_index_generation

        l1 = InMemoryRetrievalCache(maxsize=100, default_ttl_seconds=300)
        l2 = RetrievalResultCache(redis_client=redis_client, enabled=True)
        cache = TwoLevelRetrievalCache(l1_cache=l1, l2_cache=l2, enabled=True)
        hybrid = HybridRetriever(
            lexical_retriever=LexicalRetriever(reader_factory),
            cache=cache,
            state_reader=make_db_state_reader(reader_factory),
            require_state_reader=True,
        )
        warm_res = await hybrid.retrieve("compute_alpha", rid)
        assert warm_res and "compute_alpha" in warm_res[0].content

        # 2. Modify b_bad.py / add b_bad.py and fail batch 2 after batch 1 commits
        observed_mid_states: list[tuple[str | None, bool]] = []

        async def _progress_cb(payload: dict[str, Any]) -> None:
            st = await load_repository_index_state(reader_factory, rid)
            observed_mid_states.append((st.sync_status, st.is_ready))

        indexer_partial = IncrementalIndexer(
            db_session=writer_factory,
            embedding_service=_DeterministicEmbedder(fail_on_substring="compute_beta"),
            file_batch_size=1,
            invalidate_cache=lambda r, g: cache.invalidate_repository(r, new_index_version=g),
        )
        with pytest.raises(IndexingError):
            await indexer_partial.sync(
                repository_id=rid,
                scanned_files=scanned,
                root_path=str(repo_dir),
                progress_callback=_progress_cb,
                source_revision="sha_g2",
            )

        # Independent reader observed unready SYNCING mid-run and sees FAILED after run
        assert any(s == "SYNCING" and not rdy for s, rdy in observed_mid_states)
        failed_state = await load_repository_index_state(reader_factory, rid)
        assert failed_state.sync_status == "FAILED"
        assert not failed_state.is_ready

        # Guarded retriever & pipeline must fail closed even though G1 was warmed
        with pytest.raises(RepositoryIndexUnavailableError) as err_unready:
            await hybrid.retrieve("compute_alpha", rid)
        assert err_unready.value.reason == "index_not_ready"

        # 3. Retry with healthy embedder: batch 1 embeddings reused, atomically publishes G2 + SYNCED
        retry_embedder = _DeterministicEmbedder()
        indexer_retry = IncrementalIndexer(
            db_session=writer_factory,
            embedding_service=retry_embedder,
            file_batch_size=1,
            invalidate_cache=lambda r, g: cache.invalidate_repository(r, new_index_version=g),
        )
        await indexer_retry.sync(
            repository_id=rid,
            scanned_files=scanned,
            root_path=str(repo_dir),
            source_revision="sha_g2",
        )
        # Wait: batch 1 a_good.py kept valid content_hash & vector, so retry only embeds compute_beta!
        assert not any("compute_alpha" in text for batch in retry_embedder.calls for text in batch)

        g2_state = await load_repository_index_state(reader_factory, rid)
        assert g2_state.is_ready
        assert g2_state.active_index_generation != g1_state.active_index_generation

        # Warm G2 in L1, then simulate Redis outage while PG stays healthy
        l1.clear()
        g2_miss = await hybrid.retrieve("compute_beta", rid)
        assert g2_miss and "compute_beta" in g2_miss[0].content

        broken_redis = AsyncMock()
        broken_redis.get.side_effect = ConnectionError("Redis outage")
        broken_redis.set.side_effect = ConnectionError("Redis outage")
        hybrid_redis_down = HybridRetriever(
            lexical_retriever=LexicalRetriever(reader_factory),
            cache=TwoLevelRetrievalCache(l1_cache=l1, l2_cache=RetrievalResultCache(redis_client=broken_redis, enabled=True)),
            state_reader=make_db_state_reader(reader_factory),
            require_state_reader=True,
        )
        # L1 hit succeeds during Redis outage as long as PG reports SYNCED + G2
        l1_hit = await hybrid_redis_down.retrieve("compute_beta", rid)
        assert l1_hit and hybrid_redis_down.last_metrics["meta"]["cache_hit"] is True

        # PG outage must fail closed EVEN with populated L1!
        async def _pg_outage(_rid: UUID) -> Any:
            raise RuntimeError("PG connection lost")

        hybrid_pg_down = HybridRetriever(
            lexical_retriever=LexicalRetriever(reader_factory),
            cache=TwoLevelRetrievalCache(l1_cache=l1, l2_cache=None),
            state_reader=_pg_outage,
            require_state_reader=True,
        )
        with pytest.raises(RepositoryIndexUnavailableError) as err_pg:
            await hybrid_pg_down.retrieve("compute_beta", rid)
        assert err_pg.value.reason == "state_unavailable"
    finally:
        await redis_client.aclose()
        await async_engine.dispose()
        _cleanup_pg_repo(sync_engine, uid, iid, rid)
        sync_engine.dispose()


@pytest.mark.asyncio
async def test_pg_redis_separate_processes_and_overlap_generation_switch(tmp_path: Path) -> None:
    """Real PG + Redis: separate OS worker process publishes G2 without purging Process-1 L1; overlap aborts."""
    sync_url, redis_url = _require_pg_and_redis_urls()
    from redis.asyncio import Redis as AsyncRedis

    sync_engine = create_engine(sync_url)
    async_engine = create_async_engine(_to_async_pg_url(sync_url))
    reader_factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    writer_factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    redis_client = AsyncRedis.from_url(redis_url, decode_responses=True)

    uid, iid, rid = _seed_pg_repo(sync_engine)
    try:
        repo_dir = tmp_path / "mp_repo"
        repo_dir.mkdir(parents=True)
        mod_file = repo_dir / "service.py"
        mod_file.write_text("def handle_v1():\n    return 'v1_token'\n", encoding="utf-8")
        scanned = FileWalker().walk(str(repo_dir))

        idx1 = IncrementalIndexer(db_session=writer_factory, embedding_service=_DeterministicEmbedder())
        await idx1.sync(repository_id=rid, scanned_files=scanned, root_path=str(repo_dir), source_revision="rev1")

        l1 = InMemoryRetrievalCache(maxsize=100, default_ttl_seconds=300)
        l2 = RetrievalResultCache(redis_client=redis_client, enabled=True)
        cache = TwoLevelRetrievalCache(l1_cache=l1, l2_cache=l2, enabled=True)
        hybrid = HybridRetriever(
            lexical_retriever=LexicalRetriever(reader_factory),
            cache=cache,
            state_reader=make_db_state_reader(reader_factory),
            require_state_reader=True,
        )

        # Warm Process-1 L1 + L2 at G1
        res_g1 = await hybrid.retrieve("handle_v1", rid)
        assert res_g1 and "v1_token" in res_g1[0].content

        # Update file & spawn SEPARATE OS process that commits G2 in PG without clearing Process-1 L1
        mod_file.write_text("def handle_v2():\n    return 'v2_token'\n", encoding="utf-8")
        worker_script = tmp_path / "worker_pub_g2.py"
        worker_script.write_text(
            "\n".join([
                "import asyncio, os, sys",
                "from uuid import UUID",
                "from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine",
                "from ai.embeddings.client import EmbeddingProfile",
                "from indexer.incremental import IncrementalIndexer",
                "from scanner.walker import FileWalker",
                "class _E:",
                "    provider_name='gemini'; model_name='models/gemini-embedding-001'; dimensions=768; profile_version='v2'",
                "    profile=EmbeddingProfile.v2_gemini(dimensions=768)",
                "    async def embed_documents(self, texts): return [[0.6, 0.8] + [0.0]*766 for _ in texts]",
                "async def main():",
                f"    eng = create_async_engine({repr(_to_async_pg_url(sync_url))})",
                "    fac = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)",
                f"    scanned = FileWalker().walk({repr(str(repo_dir))})",
                f"    await IncrementalIndexer(db_session=fac, embedding_service=_E()).sync(repository_id=UUID({repr(str(rid))}), scanned_files=scanned, root_path={repr(str(repo_dir))}, source_revision='rev2')",
                "    await eng.dispose()",
                "asyncio.run(main())",
            ]),
            encoding="utf-8",
        )
        backend_dir = str(Path(__file__).resolve().parents[1])
        env = dict(os.environ, PYTHONPATH=backend_dir)
        proc = subprocess.run([sys.executable, str(worker_script)], env=env, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr or proc.stdout

        # Process-1 (with stale L1 still in memory!) queries PG -> switches cleanly to G2
        res_g2 = await hybrid.retrieve("handle_v2", rid)
        assert res_g2 and "v2_token" in res_g2[0].content
        assert await hybrid.retrieve("handle_v1", rid) == []

        # Overlap test: pause inside LLM generation while DB publishes G3 -> chat rejects 503 retryably!
        entered_llm = asyncio.Event()
        release_llm = asyncio.Event()

        class _BarrierLLM:
            async def generate(self, req: Any) -> LLMResponse:
                entered_llm.set()
                await release_llm.wait()
                return LLMResponse(
                    content=json.dumps({
                        "answer": "Uses handle_v2.",
                        "sources": [{"file": "service.py", "start_line": 1, "end_line": 2}],
                        "confidence": "high",
                    }),
                    model="gemini-3.8-flash",
                )

        pipeline = RAGPipeline(
            retriever=hybrid,
            llm_gateway=_BarrierLLM(),
            db_session=reader_factory,
            state_reader=make_db_state_reader(reader_factory),
            require_ready_index=True,
        )

        chat_task = asyncio.create_task(pipeline.chat("Explain handle_v2", rid, []))
        await entered_llm.wait()
        mod_file.write_text("def handle_v3():\n    return 'v3_token'\n", encoding="utf-8")
        await IncrementalIndexer(
            db_session=writer_factory, embedding_service=_DeterministicEmbedder()
        ).sync(repository_id=rid, scanned_files=FileWalker().walk(str(repo_dir)), root_path=str(repo_dir), source_revision="rev3")
        release_llm.set()

        with pytest.raises(APIError) as overlap_err:
            await chat_task
        assert overlap_err.value.status_code == 503
        assert overlap_err.value.retryable is True
    finally:
        await redis_client.aclose()
        await async_engine.dispose()
        _cleanup_pg_repo(sync_engine, uid, iid, rid)
        sync_engine.dispose()
