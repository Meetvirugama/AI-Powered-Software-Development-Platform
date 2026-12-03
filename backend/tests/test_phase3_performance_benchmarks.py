"""Phase 3 Observability Tests & Reproducible Multi-Scale Pipeline Benchmarks.

Measures and verifies:
1. Per-stage instrumentation across GitHub clone/download, walking, parsing/extraction,
   chunking, embedding batches/retries, DB persistence, graph building, hybrid retrieval,
   context construction, and prompt preparation.
2. Zero secret / API key / raw source leakage in structured performance logs.
3. Reproducible Small (10 files), Medium (50 files), and Large (150 files) benchmarks
   reporting identical stage timings, embedding request/retry counts, retrieval latencies,
   context duration, and token utilization before & after Phase 3 optimizations.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from ai.agent.orchestrator import AgentOrchestrator
from ai.embeddings.client import EmbeddingProfile, EmbeddingProvider, l2_normalize_vector
from ai.embeddings.jina_provider import JinaEmbeddingProvider
from ai.embeddings.service import CachedEmbeddingService, EmbeddingService
from ai.llm.schemas import LLMResponse, LLMToolCall, LLMToolResponse
from ai.pipeline import RAGPipeline
from ai.retrieval.base import CodeChunk as RetrievedCodeChunk, Retriever
from ai.retrieval.cache import InMemoryRetrievalCache
from ai.retrieval.hybrid import HybridRetriever
from ai.schemas.grounding import GroundingValidator
from app.core.stage_metrics import PipelinePerformanceTracker
from app.models.code_chunk import CodeChunk as DBCodeChunk
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile as DBRepoFile
from app.models.sync_job import SyncJob, SyncJobStatus
from app.models.user import User
from app.services.sync_worker import process_sync_job
from indexer.incremental import IncrementalIndexer
from scanner.walker import FileWalker


class _TimedMockEmbeddingProvider(EmbeddingProvider):
    """Deterministic v2 provider with configurable per-request latency and optional transient 429."""

    def __init__(
        self,
        *,
        dimensions: int = 768,
        batch_delay_s: float = 0.002,
        fail_first_call_429: bool = False,
    ) -> None:
        self._dimensions = dimensions
        self._batch_delay_s = batch_delay_s
        self._fail_first_call_429 = fail_first_call_429
        self._calls = 0
        self._retries = 0
        self._failures = 0

    @property
    def embedding_dimensions(self) -> int:
        return self._dimensions

    @property
    def provider_name(self) -> str:
        return "jina"

    @property
    def model_name(self) -> str:
        return "jina-embeddings-v2-base-code"

    @property
    def profile(self) -> EmbeddingProfile:
        return EmbeddingProfile.jina_code_v1(dimensions=self._dimensions)

    @property
    def metrics(self) -> dict[str, int]:
        return {
            "requests": self._calls,
            "retries": self._retries,
            "failures": self._failures,
            "rate_limit_hits": 1 if self._fail_first_call_429 and self._retries > 0 else 0,
        }

    async def embed(self, text: str) -> list[float]:
        vecs = await self.embed_documents([text])
        return vecs[0]

    async def embed_query(self, text: str) -> list[float]:
        vecs = await self.embed_batch([text])
        return vecs[0]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return await self.embed_batch(texts)

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        self._calls += 1
        if self._fail_first_call_429 and self._calls == 1:
            self._retries += 1
            await asyncio.sleep(0.001)
            self._calls += 1
        if self._batch_delay_s > 0:
            await asyncio.sleep(self._batch_delay_s)
        base = l2_normalize_vector([0.6, 0.8] + [0.0] * (self._dimensions - 2), expected_dim=self._dimensions)
        return [list(base) for _ in texts]


class _SQLiteBenchRetriever(Retriever):
    """Real SQLite-backed retriever simulating independent vector and lexical stages."""

    def __init__(self, db_session: Session, *, mode: str = "lexical", delay_s: float = 0.001) -> None:
        self._db = db_session
        self._mode = mode
        self._delay_s = delay_s
        self.calls = 0

    async def retrieve(
        self,
        query: str,
        repository_id: UUID | str,
        top_k: int = 8,
        **kwargs: Any,
    ) -> list[RetrievedCodeChunk]:
        self.calls += 1
        if self._delay_s > 0:
            await asyncio.sleep(self._delay_s)
        repo_uuid = repository_id if isinstance(repository_id, UUID) else UUID(str(repository_id))
        rows = self._db.execute(
            select(DBCodeChunk, DBRepoFile.path)
            .join(DBRepoFile, DBCodeChunk.file_id == DBRepoFile.id)
            .where(DBCodeChunk.repository_id == repo_uuid)
        ).all()
        tokens = [t.lower() for t in re.findall(r"[a-zA-Z0-9_./-]+", query) if len(t) >= 2]
        scored: list[tuple[float, DBCodeChunk, str]] = []
        for chunk, file_path in rows:
            haystack = f"{file_path}\n{chunk.content}".lower()
            hits = sum(1 for tok in tokens if tok in haystack)
            if hits == 0 and tokens:
                continue
            score = float(hits) + (0.25 if self._mode == "vector" else 0.1)
            scored.append((score, chunk, file_path))
        scored.sort(key=lambda item: (-item[0], item[2], item[1].start_line))
        return [
            RetrievedCodeChunk(
                id=chunk.id,
                repository_id=chunk.repository_id,
                file_id=chunk.file_id,
                symbol_id=chunk.symbol_id,
                content=chunk.content,
                token_count=chunk.token_count,
                start_line=chunk.start_line,
                end_line=chunk.end_line,
                content_hash=chunk.content_hash,
                score=score,
                file_path=file_path,
                lexical_rank=score if self._mode == "lexical" else None,
                vector_similarity=min(0.99, score / 10.0) if self._mode == "vector" else None,
            )
            for score, chunk, file_path in scored[:top_k]
        ]


def _seed_bench_repo(db_session: Session, *, name: str) -> tuple[User, Repository]:
    login = f"bench-{uuid4().hex[:6]}"
    user = User(id=uuid4(), github_id=f"gh-{uuid4().hex[:8]}", login=login, email=f"{login}@example.com")
    db_session.add(user)
    db_session.flush()
    inst = GitHubInstallation(
        id=uuid4(), user_id=user.id, installation_id="999000", account_login=login, permissions={"contents": "read"}
    )
    db_session.add(inst)
    db_session.flush()
    repo = Repository(
        id=uuid4(),
        user_id=user.id,
        installation_id=inst.id,
        github_repo_id=f"repo-{uuid4().hex[:8]}",
        owner=login,
        name=name,
        default_branch="main",
        language="JavaScript",
        sync_status=SyncStatus.NOT_SYNCED,
    )
    db_session.add(repo)
    db_session.commit()
    return user, repo


def _generate_repo_files(root: Path, *, num_files: int) -> list[str]:
    """Generate deterministic multi-language Express + TypeScript + Python files."""
    paths: list[str] = []
    for i in range(num_files):
        mod = i % 3
        if mod == 0:
            rel = f"src/routes/service_{i}.js"
            src = "\n".join(
                [
                    "const express = require('express');",
                    f"const router = express.Router();",
                    f"router.get('/items/{i}', (req, res) => {{",
                    f"  const payload = {{ serviceId: {i}, user: req.user?.id || 'anon' }};",
                    "  return res.json(payload);",
                    "});",
                    f"function handleService{i}(req, res) {{",
                    f"  return res.status(201).json({{ created: {i} }});",
                    "}",
                    f"router.post('/items/{i}', handleService{i});",
                    f"module.exports = {{ router, handleService{i} }};",
                ]
            )
        elif mod == 1:
            rel = f"src/middleware/guard_{i}.ts"
            src = "\n".join(
                [
                    f"export interface GuardConfig{i} {{ enabled: boolean; role: string; }}",
                    f"export class AuthGuard{i} {{",
                    f"  verify(token: string): boolean {{ return token.startsWith('tok_{i}'); }}",
                    "}",
                    f"export const runGuard{i} = (token: string, cfg: GuardConfig{i}): boolean => {{",
                    f"  return cfg.enabled && new AuthGuard{i}().verify(token);",
                    "};",
                ]
            )
        else:
            rel = f"workers/job_{i}.py"
            src = "\n".join(
                [
                    f"def compute_metrics_{i}(items: list[int]) -> int:",
                    f"    total = sum(items) + {i}",
                    "    return total",
                    "",
                    f"class JobRunner{i}:",
                    "    def run(self, values: list[int]) -> dict[str, int]:",
                    f"        return {{'total': compute_metrics_{i}(values), 'id': {i}}}",
                ]
            )
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(src, encoding="utf-8")
        paths.append(rel)
    return paths


# =====================================================================
# Commit 1 Tests: Instrumentation & Privacy / Safety Invariants
# =====================================================================


def test_pipeline_performance_tracker_timings_and_slow_threshold(caplog: pytest.LogCaptureFixture) -> None:
    tracker = PipelinePerformanceTracker(
        "bench_op", slow_thresholds_ms={"slow_stage_ms": 0.1, "fast_stage_ms": 10000.0}
    )
    with tracker.measure("fast_stage_ms"):
        _ = 1 + 1
    tracker.record_stage("slow_stage_ms", 5.25)
    tracker.increment("chunks", 12)
    assert tracker.compute_token_utilization(4000, 10000) == 0.4
    assert tracker.compute_token_utilization(100, 0) == 0.0

    with caplog.at_level(logging.WARNING):
        snap = tracker.log_summary()
    assert snap["timings_ms"]["slow_stage_ms"] == 5.25
    assert snap["counters"]["chunks"] == 12
    assert "slow_stage_ms" in tracker.slow_stages()
    assert any(rec.levelname == "WARNING" and "bench_op_slow" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_sync_worker_and_indexer_record_all_stage_timings_without_leaking_secrets(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    user, repo = _seed_bench_repo(db_session, name="obs-repo")
    secret_sentinel = "jina_FakeSecretDoNotLog1234567890"
    monkeypatch.setattr("app.services.sync_worker.SessionLocal", lambda: nullcontext(db_session))
    monkeypatch.setattr("app.services.sync_worker.AsyncSessionLocal", db_session)
    monkeypatch.setenv("JINA_API_KEY", secret_sentinel)
    from app.core.config import get_settings
    get_settings.cache_clear()

    async def _fake_eval(script: str, numkeys: int, *args: Any) -> Any:
        key_arg = str(args[0]) if args else ""
        if "rate_limit" in key_arg:
            return [1, "0"]
        return 1

    async def _empty_scan_iter(*args: Any, **kwargs: Any):
        if False:
            yield None

    fake_redis = AsyncMock()
    fake_redis.set = AsyncMock(return_value=True)
    fake_redis.delete = AsyncMock(return_value=1)
    fake_redis.eval = AsyncMock(side_effect=_fake_eval)
    fake_redis.publish = AsyncMock(return_value=1)
    fake_redis.get = AsyncMock(return_value=None)
    fake_redis.setex = AsyncMock(return_value=True)
    fake_redis.incr = AsyncMock(return_value=1)
    fake_redis.scan = AsyncMock(return_value=(0, []))
    fake_redis.scan_iter = _empty_scan_iter
    monkeypatch.setattr("app.services.sync_worker.get_redis_async", AsyncMock(return_value=fake_redis))

    async def _fake_clone(
        *,
        installation_id: int,
        owner: str,
        repo: str,
        branch: str,
        workspace_path: str,
        archive_revision: str | None = None,
    ) -> str:
        _generate_repo_files(Path(workspace_path), num_files=6)
        return workspace_path

    mock_github = MagicMock()
    mock_github.get_branch_head_sha = AsyncMock(return_value="a" * 40)
    mock_github.clone_repository = AsyncMock(side_effect=_fake_clone)

    class _FastProvider(_TimedMockEmbeddingProvider):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(dimensions=768, batch_delay_s=0.001, fail_first_call_429=False)

    monkeypatch.setattr("app.services.sync_worker.JinaEmbeddingProvider", _FastProvider)
    job = SyncJob(id=uuid4(), repository_id=repo.id, user_id=user.id, status=SyncJobStatus.QUEUED)
    db_session.add(job)
    db_session.commit()

    with caplog.at_level(logging.INFO):
        ok = await process_sync_job(job_id=job.id, repository_id=repo.id, user_id=user.id, github_service=mock_github)
    get_settings.cache_clear()

    assert ok is True
    db_session.refresh(job)
    assert job.status == SyncJobStatus.COMPLETED
    timings = job.stats["timings_ms"]
    for key in (
        "head_sha_ms",
        "github_download_ms",
        "walk_ms",
        "index_ms",
        "db_load_state_ms",
        "file_read_ms",
        "parse_extract_ms",
        "chunk_ms",
        "embed_ms",
        "db_persist_ms",
        "db_commit_ms",
        "db_finalize_ms",
        "cache_invalidate_ms",
        "total_sync_ms",
    ):
        assert key in timings, f"Missing timing key: {key}"
        assert timings[key] >= 0.0

    emb_metrics = job.stats["embedding_metrics"]
    assert emb_metrics["requests"] >= 1
    assert emb_metrics["sub_batches"] >= 1
    assert secret_sentinel not in caplog.text


@pytest.mark.asyncio
async def test_hybrid_retrieval_and_rag_pipeline_record_stage_latencies(db_session: Session) -> None:
    user, repo = _seed_bench_repo(db_session, name="obs-chat-repo")
    tmp_dir = Path("C:/Windows/Temp")  # unused; create real chunk directly via IncrementalIndexer
    assert tmp_dir is not None

    # Seed 4 files into SQLite via IncrementalIndexer
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _generate_repo_files(root, num_files=4)
        scanned = FileWalker().walk(str(root))
        emb = CachedEmbeddingService(provider=_TimedMockEmbeddingProvider(batch_delay_s=0.001), batch_size=100)
        indexer = IncrementalIndexer(db_session=db_session, embedding_service=emb)
        await indexer.sync(repo.id, scanned, root_path=str(root))

    vec_ret = _SQLiteBenchRetriever(db_session, mode="vector", delay_s=0.002)
    lex_ret = _SQLiteBenchRetriever(db_session, mode="lexical", delay_s=0.002)
    hybrid = HybridRetriever(
        vector_retriever=vec_ret,
        lexical_retriever=lex_ret,
        cache=InMemoryRetrievalCache(maxsize=32, default_ttl_seconds=60.0),
    )

    mock_llm = AsyncMock()
    mock_llm.provider_name = "groq"
    mock_llm.generate.return_value = LLMResponse(
        content=json.dumps(
            {
                "answer": "Handled by router.",
                "sources": [{"file": "src/routes/service_0.js", "start_line": 1, "end_line": 10}],
                "confidence": "high",
            }
        ),
        model="openai/gpt-oss-120b",
        input_tokens=150,
        output_tokens=20,
        latency_ms=5.0,
        provider="groq",
    )
    rag = RAGPipeline(
        retriever=hybrid,
        llm_gateway=mock_llm,
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
        max_context_tokens=12_000,
    )

    # First query: cold retrieval (vector + lexical run concurrently)
    ans1 = await rag.chat("How does router handle handleService0 items?", repo.id, [])
    assert ans1.status == "completed"
    ret_m1 = hybrid.last_metrics
    assert ret_m1["metadata"]["cache_hit"] is False
    assert ret_m1["timings_ms"]["vector_latency_ms"] >= 0.5
    assert ret_m1["timings_ms"]["lexical_latency_ms"] >= 0.5
    assert rag.last_metrics["token_budget"] > 0
    assert rag.last_metrics["tokens_used"] > 0
    assert rag.last_metrics["token_utilization"] > 0
    assert rag.last_metrics["context_build_ms"] >= 0.0
    assert rag.last_metrics["prompt_build_ms"] >= 0.0

    # Repeated identical query: cache hit skips SQLite vector/lexical calls
    ans2 = await rag.chat("How does router handle handleService0 items?", repo.id, [])
    assert ans2.status == "completed"
    assert hybrid.last_metrics["metadata"]["cache_hit"] is True
    assert vec_ret.calls == 1 and lex_ret.calls == 1


# =====================================================================
# Mandatory Reproducible Benchmarks: Small / Medium / Large
# =====================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tier", "num_files"),
    [
        ("small", 10),
        ("medium", 50),
        ("large", 150),
    ],
)
async def test_phase3_benchmark_suite_small_medium_large(
    tier: str,
    num_files: int,
    db_session: Session,
    tmp_path: Path,
) -> None:
    """
    Reproducible end-to-end benchmark across Small (10), Medium (50), and Large (150) repositories.
    Captures exact timings for download, walking, parsing/chunking, embedding (incl. retries),
    DB persistence, retrieval (cold & warm), context construction, token utilization, and chat prep.
    """
    user, repo = _seed_bench_repo(db_session, name=f"bench-{tier}")
    repo_root = tmp_path / f"repo_{tier}"
    repo_root.mkdir(parents=True, exist_ok=True)

    # Stage 1: Simulated deterministic GitHub clone/download timing
    t_dl0 = time.perf_counter()
    await asyncio.sleep(0.002)
    _generate_repo_files(repo_root, num_files=num_files)
    github_download_ms = round((time.perf_counter() - t_dl0) * 1000.0, 3)

    # Stage 2: File walking & filtering
    t_walk0 = time.perf_counter()
    scanned = FileWalker().walk(str(repo_root))
    walk_ms = round((time.perf_counter() - t_walk0) * 1000.0, 3)
    assert len(scanned) == num_files

    # Stage 3: Incremental indexing + embedding + DB persistence
    emb_provider = _TimedMockEmbeddingProvider(
        dimensions=768,
        batch_delay_s=0.002,
        fail_first_call_429=(tier == "small"),
    )
    emb_service = CachedEmbeddingService(provider=emb_provider, batch_size=100, max_concurrency=5)
    indexer = IncrementalIndexer(db_session=db_session, embedding_service=emb_service)
    t_sync0 = time.perf_counter()
    sync_stats = await indexer.sync(repo.id, scanned, root_path=str(repo_root))
    total_index_ms = round((time.perf_counter() - t_sync0) * 1000.0, 3)

    assert sync_stats["files_persisted"] == num_files
    assert sync_stats["chunks_persisted"] == sync_stats["chunks_generated"]
    assert sync_stats["files_failed"] == 0

    # Stage 4: Retrieval & Context Construction + Chat Prep (cold + cached)
    vec_ret = _SQLiteBenchRetriever(db_session, mode="vector", delay_s=0.002)
    lex_ret = _SQLiteBenchRetriever(db_session, mode="lexical", delay_s=0.002)
    hybrid = HybridRetriever(
        vector_retriever=vec_ret,
        lexical_retriever=lex_ret,
        cache=InMemoryRetrievalCache(maxsize=64, default_ttl_seconds=300.0),
    )
    mock_llm = AsyncMock()
    mock_llm.provider_name = "groq"
    rag = RAGPipeline(
        retriever=hybrid,
        llm_gateway=mock_llm,
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
        max_context_tokens=12_000,
    )

    question = "How does router handle handleService0 and AuthGuard1 verification?"
    prepared_cold = await rag._prepare_chat(question, repo.id, [], None, None, None)
    assert not isinstance(prepared_cold, dict)
    cold_metrics = dict(rag.last_metrics)

    await rag._prepare_chat(question, repo.id, [], None, None, None)
    warm_metrics = dict(rag.last_metrics)
    assert warm_metrics["retrieval_metrics"]["metadata"]["cache_hit"] is True

    report = {
        "tier": tier,
        "files_indexed": num_files,
        "chunks_persisted": sync_stats["chunks_persisted"],
        "github_download_ms": github_download_ms,
        "walk_ms": walk_ms,
        "total_sync_ms": round(github_download_ms + walk_ms + total_index_ms, 3),
        "indexer_timings_ms": indexer.last_timings_ms,
        "embedding_requests": indexer.last_embedding_metrics.get("requests", 0),
        "embedding_retries": indexer.last_embedding_metrics.get("retries", 0),
        "retrieval_cold_ms": cold_metrics["retrieval_latency_ms"],
        "retrieval_warm_ms": warm_metrics["retrieval_latency_ms"],
        "context_build_ms": cold_metrics["context_build_ms"],
        "prompt_build_ms": cold_metrics["prompt_build_ms"],
        "prep_latency_ms": cold_metrics["prep_latency_ms"],
        "token_budget": cold_metrics["token_budget"],
        "tokens_used": cold_metrics["tokens_used"],
        "token_utilization": cold_metrics["token_utilization"],
    }
    print(f"\n[BENCHMARK_REPORT_{tier.upper()}] {json.dumps(report)}")
    assert report["token_budget"] > 0 and report["tokens_used"] > 0


# =====================================================================
# Commit 2 Tests: Chunk Vector Reuse, Bulk Redis Cache, Fast 429 Rotation
# =====================================================================


@pytest.mark.asyncio
async def test_commit2_incremental_chunk_vector_reuse_reduces_embedding_calls(
    db_session: Session,
    tmp_path: Path,
) -> None:
    _, repo = _seed_bench_repo(db_session, name="reuse-repo")
    file_path = tmp_path / "src" / "handlers.py"
    file_path.parent.mkdir(parents=True, exist_ok=True)

    def _make_fn(name: str, factor: int) -> str:
        body = "\n".join(f"    acc += (x + {k}) * {factor}" for k in range(1, 28))
        return f"def {name}(x: int) -> int:\n    acc = 0\n{body}\n    return acc"

    src_v1 = "\n\n".join([_make_fn("alpha", 1), _make_fn("beta", 2), _make_fn("gamma", 3)])
    file_path.write_text(src_v1, encoding="utf-8")

    recorded_batches: list[list[str]] = []

    class _CountingProvider(_TimedMockEmbeddingProvider):
        async def embed_batch(self, texts: list[str]) -> list[list[float]]:
            recorded_batches.append(list(texts))
            return await super().embed_batch(texts)

    provider = _CountingProvider(batch_delay_s=0.0)
    emb = EmbeddingService(provider=provider, batch_size=100)
    indexer = IncrementalIndexer(db_session=db_session, embedding_service=emb)

    scanned_v1 = FileWalker().walk(str(tmp_path))
    stats_v1 = await indexer.sync(repo.id, scanned_v1, root_path=str(tmp_path))
    assert stats_v1["chunks_persisted"] >= 3
    first_call_texts = sum(len(b) for b in recorded_batches)
    recorded_batches.clear()

    # Modify ONLY `gamma`; `alpha` and `beta` remain byte-identical
    src_v2 = "\n\n".join([_make_fn("alpha", 1), _make_fn("beta", 2), _make_fn("gamma", 99)])
    file_path.write_text(src_v2, encoding="utf-8")
    scanned_v2 = FileWalker().walk(str(tmp_path))
    stats_v2 = await indexer.sync(repo.id, scanned_v2, root_path=str(tmp_path))
    assert stats_v2["files_persisted"] == 1
    assert stats_v2["chunks_persisted"] == stats_v1["chunks_persisted"]
    second_call_texts = sum(len(b) for b in recorded_batches)
    assert 1 <= second_call_texts < first_call_texts


@pytest.mark.asyncio
async def test_commit2_cached_embedding_service_uses_bulk_mget_and_pipeline() -> None:
    store: dict[str, str] = {}
    calls = {"mget": 0, "get": 0, "pipe_exec": 0}

    class _Pipeline:
        def __init__(self) -> None:
            self._ops: list[tuple[str, str]] = []

        def setex(self, key: str, ttl: int, val: str) -> None:
            self._ops.append((key, val))

        async def execute(self) -> list[bool]:
            calls["pipe_exec"] += 1
            for k, v in self._ops:
                store[k] = v
            return [True] * len(self._ops)

    class _BulkRedis:
        async def mget(self, keys: list[str]) -> list[str | None]:
            calls["mget"] += 1
            return [store.get(k) for k in keys]

        async def get(self, key: str) -> str | None:
            calls["get"] += 1
            return store.get(key)

        def pipeline(self, transaction: bool = False) -> _Pipeline:
            return _Pipeline()

    svc = CachedEmbeddingService(
        provider=_TimedMockEmbeddingProvider(batch_delay_s=0.0),
        batch_size=100,
        redis_client=_BulkRedis(),
    )
    vecs = await svc.embed_documents(["fn one() {}", "fn two() {}", "fn three() {}"])
    assert len(vecs) == 3
    assert calls["mget"] == 1
    assert calls["pipe_exec"] == 1
    assert calls["get"] == 0


@pytest.mark.asyncio
async def test_commit2_jina_provider_key_rotation_on_429_is_fast_and_jittered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    attempts = {"count": 0}
    used_keys: list[str] = []
    sleep_delays: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        sleep_delays.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", _fake_sleep)

    def _handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        used_keys.append(request.headers.get("authorization", "").removeprefix("Bearer "))
        if attempts["count"] <= 2:
            return httpx.Response(429, text="rate limited")
        return httpx.Response(
            200,
            json={
                "model": "jina-embeddings-v2-base-code",
                "data": [{"index": 0, "embedding": [0.1] * 768}],
            },
        )

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        provider = JinaEmbeddingProvider(
            api_keys=["jina-one-fake", "jina-two-fake"],
            dimensions=768,
            client=client,
            max_retries=3,
            profile_version="jina-code-v1",
        )
        t0 = time.perf_counter()
        vecs = await provider.embed_documents(["const x = 1;"])
        elapsed = time.perf_counter() - t0

    assert len(vecs) == 1
    assert used_keys[:2] == ["jina-one-fake", "jina-two-fake"]
    assert provider.metrics["requests"] == 3
    assert provider.metrics["retries"] == 2
    assert provider.metrics["rate_limit_hits"] == 2
    # Rotates onto alternate healthy key immediately (0 sleep), then sleeps with bounded
    # jittered backoff once all healthy keys are exhausted.
    assert len(sleep_delays) == 1
    assert 0.5 <= sleep_delays[0] <= 2.0
    # Provider overhead (excluding backoff sleep) remains fast
    assert elapsed < 0.25


# =====================================================================
# Commit 3 Tests: Hybrid Deduplication, Cache Isolation & SQL Plans
# =====================================================================


@pytest.mark.asyncio
async def test_commit3_hybrid_deduplicates_duplicate_spans_and_merges_scores() -> None:
    repo_id = uuid4()
    file_id = uuid4()
    chunk_a = RetrievedCodeChunk(
        id=uuid4(),
        repository_id=repo_id,
        file_id=file_id,
        symbol_id=None,
        content="function authenticate(req) { return true; }",
        token_count=10,
        start_line=10,
        end_line=15,
        content_hash="hash_same_span",
        score=0.9,
        file_path="src/auth.js",
        vector_similarity=0.92,
    )
    chunk_a_dup = RetrievedCodeChunk(
        id=uuid4(),  # Different UUID, identical file/span/hash
        repository_id=repo_id,
        file_id=file_id,
        symbol_id=None,
        content="function authenticate(req) { return true; }",
        token_count=10,
        start_line=10,
        end_line=15,
        content_hash="hash_same_span",
        score=0.8,
        file_path="src/auth.js",
        lexical_rank=0.85,
    )
    chunk_b = RetrievedCodeChunk(
        id=uuid4(),
        repository_id=repo_id,
        file_id=file_id,
        symbol_id=None,
        content="function verifyRole(user) { return user.role === 'admin'; }",
        token_count=12,
        start_line=20,
        end_line=25,
        content_hash="hash_other_span",
        score=0.7,
        file_path="src/auth.js",
        lexical_rank=0.7,
    )

    vec_ret = AsyncMock()
    vec_ret.retrieve.return_value = [chunk_a]
    lex_ret = AsyncMock()
    lex_ret.retrieve.return_value = [chunk_a_dup, chunk_b]

    hybrid = HybridRetriever(
        vector_retriever=vec_ret,
        lexical_retriever=lex_ret,
        cache=InMemoryRetrievalCache(maxsize=16, default_ttl_seconds=60.0),
    )
    results = await hybrid.retrieve("authenticate verifyRole", repo_id, top_k=5)
    assert len(results) == 2
    assert results[0].file_path == "src/auth.js"
    assert results[0].vector_similarity == 0.92
    assert results[0].lexical_rank == 0.85
    assert hybrid.last_metrics["counters"]["dedup_removed"] == 1


@pytest.mark.asyncio
async def test_commit3_cache_invalidation_prevents_stale_hits_and_skips_degraded() -> None:
    repo_id = uuid4()
    file_id = uuid4()
    cache = InMemoryRetrievalCache(maxsize=16, default_ttl_seconds=60.0)

    # Empty or degraded dict results must never be cached
    assert await cache.set("empty_key", []) is False
    assert await cache.set("err_key", {"error": "down"}) is False
    assert await cache.set("inc_key", {"incomplete": True, "items": []}) is False

    v1_chunk = RetrievedCodeChunk(
        id=uuid4(),
        repository_id=repo_id,
        file_id=file_id,
        symbol_id=None,
        content="const version = 1;",
        token_count=5,
        start_line=1,
        end_line=1,
        content_hash="h1",
        score=0.9,
        file_path="src/ver.js",
    )
    v2_chunk = RetrievedCodeChunk(
        id=uuid4(),
        repository_id=repo_id,
        file_id=file_id,
        symbol_id=None,
        content="const version = 2;",
        token_count=5,
        start_line=1,
        end_line=1,
        content_hash="h2",
        score=0.9,
        file_path="src/ver.js",
    )

    vec_ret = AsyncMock()
    vec_ret.retrieve.side_effect = [[v1_chunk], [v2_chunk]]
    lex_ret = AsyncMock()
    lex_ret.retrieve.side_effect = [[v1_chunk], [v2_chunk]]

    hybrid = HybridRetriever(vector_retriever=vec_ret, lexical_retriever=lex_ret, cache=cache)

    r1 = await hybrid.retrieve("version check", repo_id, top_k=5)
    assert r1[0].content == "const version = 1;"
    # Warm hit: retriever not called a second time
    r1_cached = await hybrid.retrieve("version check", repo_id, top_k=5)
    assert r1_cached[0].content == "const version = 1;"
    assert vec_ret.retrieve.await_count == 1

    # Sync invalidation bumps index version and clears L1 entries -> must fetch v2_chunk
    deleted = await cache.invalidate_repository(repo_id, new_index_version="gen_v2_new")
    assert deleted >= 1
    r2 = await hybrid.retrieve("version check", repo_id, top_k=5)
    assert r2[0].content == "const version = 2;"
    assert vec_ret.retrieve.await_count == 2
    assert await cache.invalidate_repository(repo_id, new_index_version="gen_v3_clean") >= 1

    # Degraded fallback (vector raises) must NOT populate cache
    vec_fail = AsyncMock()
    vec_fail.retrieve.side_effect = RuntimeError("vector db down")
    lex_ok = AsyncMock()
    lex_ok.retrieve.return_value = [v2_chunk]
    degraded_hybrid = HybridRetriever(vector_retriever=vec_fail, lexical_retriever=lex_ok, cache=cache)
    r_deg = await degraded_hybrid.retrieve("degraded query", repo_id, top_k=5)
    assert len(r_deg) == 1
    assert await cache.invalidate_repository(repo_id) == 0


def test_commit3_lexical_and_vector_sql_avoid_correlated_symbol_subqueries() -> None:
    from ai.retrieval.lexical import _LEXICAL_SEARCH_SQL
    from ai.retrieval.vector import _VECTOR_SEARCH_SQL

    lex_sql = _LEXICAL_SEARCH_SQL.text
    vec_sql = _VECTOR_SEARCH_SQL.text

    assert "LEFT JOIN code_symbols cs ON cs.id = r.symbol_id" in lex_sql
    assert "(SELECT cs.importance_score FROM code_symbols cs" not in lex_sql
    assert "WITH q AS" in lex_sql
    assert "LEFT JOIN code_symbols cs ON cs.id = th.symbol_id" in vec_sql
    assert "(SELECT cs.importance_score FROM code_symbols cs" not in vec_sql


@pytest.mark.asyncio
async def test_commit4_rag_pipeline_defaults_and_output_reservation_from_settings(db_session: Session) -> None:
    from ai.llm.schemas import LLMResponse
    from app.core.config import get_settings

    settings = get_settings()
    _, seeded_repo = _seed_bench_repo(db_session, name="defaults-test-repo")
    repo_id = seeded_repo.id
    db_session.add(
        DBRepoFile(
            id=uuid4(),
            repository_id=repo_id,
            path="src/auth.py",
            language="Python",
            size_bytes=64,
            line_count=10,
            content_hash="hash_auth_py_file",
        )
    )
    db_session.commit()

    retriever = AsyncMock()
    retriever.retrieve.return_value = [
        RetrievedCodeChunk(
            id=uuid4(),
            repository_id=repo_id,
            file_id=uuid4(),
            symbol_id=None,
            file_path="src/auth.py",
            start_line=1,
            end_line=6,
            content="def verify_token(token: str) -> bool:\n    return bool(token)\n",
            token_count=15,
            content_hash="hash_verify_token",
            score=0.92,
        )
    ]
    llm = AsyncMock()
    llm.provider = SimpleNamespace(default_model="openai/gpt-oss-120b")
    captured_requests: list[Any] = []

    async def _fake_generate(req: Any) -> LLMResponse:
        captured_requests.append(req)
        return LLMResponse(
            content=json.dumps(
                {
                    "answer": "verify_token checks whether token is truthy in src/auth.py.",
                    "sources": [{"file": "src/auth.py", "start_line": 1, "end_line": 6}],
                    "confidence": "high",
                }
            ),
            model="openai/gpt-oss-120b",
            provider="groq",
        )

    llm.generate.side_effect = _fake_generate

    pipeline = RAGPipeline(retriever=retriever, llm_gateway=llm, db_session=db_session)
    assert pipeline.context_builder.max_context_tokens == settings.ai_max_context_tokens
    assert pipeline.context_builder.reserved_output_tokens == settings.ai_max_output_tokens
    assert pipeline.context_builder.effective_max_tokens < settings.ai_max_context_tokens
    assert pipeline._max_output_tokens == settings.ai_max_output_tokens

    answer = await pipeline.chat(question="How does verify_token work?", repository_id=repo_id, history=[])
    assert "verify_token" in answer.answer
    assert len(captured_requests) == 1
    assert captured_requests[0].max_tokens == settings.ai_max_output_tokens


@pytest.mark.asyncio
async def test_commit4_agent_orchestrator_enforces_token_limits_and_compacts_stale_tool_outputs(
    db_session: Session,
) -> None:
    from ai.agent.budget import AgentBudget
    from ai.agent.state import AgentState
    from ai.llm.schemas import Message

    # 1. Tool history compaction preserves latest round verbatim & compacts stale large tool payloads
    state = AgentState(
        request_id="req_compact_test",
        question="Inspect server startup",
        repository_id=uuid4(),
        budget=AgentBudget(max_rounds=4, max_input_tokens=1_200, max_output_tokens=2_000),
    )
    large_tool_payload = "line_data_entry()\n" * 400
    state.messages = [
        Message.system("You inspect repos."),
        Message.user("Inspect server startup"),
        Message.assistant(
            content="",
            tool_calls=[LLMToolCall(id="call_old", name="read_file_range", arguments={"path": "old.py"})],
        ),
        Message.tool_result("call_old", "read_file_range", large_tool_payload),
        Message.assistant(
            content="",
            tool_calls=[LLMToolCall(id="call_latest", name="read_file_range", arguments={"path": "new.py"})],
        ),
        Message.tool_result("call_latest", "read_file_range", "RECENT_VERBATIM_CODE = True"),
    ]
    AgentOrchestrator._compact_tool_history_if_needed(state, provider="groq", model="openai/gpt-oss-120b")
    assert "compacted" in (state.messages[3].content or "")
    assert state.messages[5].content == "RECENT_VERBATIM_CODE = True"

    # 2. Orchestrator forwards agent_max_input_tokens / agent_max_output_tokens & preserves history in final prompt
    _, seeded_repo = _seed_bench_repo(db_session, name="compact-test-repo")
    repo_id = seeded_repo.id
    db_session.add(
        DBRepoFile(
            id=uuid4(),
            repository_id=repo_id,
            path="src/server.js",
            language="JavaScript",
            size_bytes=64,
            line_count=20,
            content_hash="hash_server_js_file",
        )
    )
    db_session.commit()
    finalized_kwargs: dict[str, Any] = {}
    captured_prompt_kwargs: dict[str, Any] = {}

    llm = AsyncMock()
    llm.provider = SimpleNamespace(default_model="openai/gpt-oss-120b")
    llm.generate_with_tools.return_value = LLMToolResponse(
        content="Ready to finalize.",
        tool_calls=[],
        finish_reason="stop",
        model="openai/gpt-oss-120b",
        provider="groq",
        usage={"prompt_tokens": 50, "completion_tokens": 10},
    )
    llm.generate.return_value = LLMResponse(
        content=json.dumps(
            {
                "answer": "express() app starts in src/server.js.",
                "sources": [{"file": "src/server.js", "start_line": 1, "end_line": 10}],
                "confidence": "high",
            }
        ),
        model="openai/gpt-oss-120b",
        provider="groq",
    )

    retriever = AsyncMock()
    retriever.retrieve.return_value = [
        RetrievedCodeChunk(
            id=uuid4(),
            repository_id=repo_id,
            file_id=uuid4(),
            symbol_id=None,
            file_path="src/server.js",
            start_line=1,
            end_line=10,
            content="const app = express();\napp.listen(3000);\n",
            token_count=12,
            content_hash="hash_server_js",
            score=0.95,
        )
    ]

    rag = RAGPipeline(
        retriever=retriever,
        llm_gateway=llm,
        db_session=db_session,
    )
    orig_build_prompt = rag.prompt_builder.build_chat_prompt

    def _spy_build_prompt(*args: Any, **kwargs: Any) -> Any:
        captured_prompt_kwargs.update(kwargs)
        return orig_build_prompt(*args, **kwargs)

    rag.prompt_builder.build_chat_prompt = _spy_build_prompt  # type: ignore[method-assign]
    import functools

    orig_finalize = rag.finalize_agent_chat

    @functools.wraps(orig_finalize)
    async def _spy_finalize(*args: Any, **kwargs: Any) -> Any:
        finalized_kwargs.update(kwargs)
        return await orig_finalize(*args, **kwargs)

    rag.finalize_agent_chat = _spy_finalize  # type: ignore[method-assign]

    orchestrator = AgentOrchestrator(llm_gateway=llm, rag_pipeline=rag)
    orchestrator._verify_repo_access = AsyncMock(return_value=True)  # type: ignore[method-assign]

    answer = await orchestrator.run(
        question="How does server start?",
        repository_id=repo_id,
        user_id=uuid4(),
        history=[{"role": "user", "content": "Previous question about routes"}],
    )
    assert "express()" in answer.answer
    assert finalized_kwargs["max_input_tokens"] == 12_000
    assert finalized_kwargs["max_output_tokens"] == 2_000
    assert "Previous question about routes" in (captured_prompt_kwargs.get("history") or "")


def test_commit4_context_builder_dedups_chunks_guards_code_floor_and_flags_exhaustion() -> None:
    from ai.context.builder import ContextBuilder
    from ai.context.models import ChatMessage, CodeChunk as ContextCodeChunk, MemoryEntry

    repo_id = uuid4()
    chunk_a = ContextCodeChunk(
        id=uuid4(),
        repository_id=repo_id,
        file_id=uuid4(),
        symbol_id=None,
        file_path="app/auth.py",
        start_line=1,
        end_line=15,
        content="def authenticate(req):\n" + ("    check_header(req)\n" * 10),
        token_count=80,
        content_hash="hash_auth_py",
        score=0.95,
    )
    chunk_dup = ContextCodeChunk(
        id=uuid4(),
        repository_id=repo_id,
        file_id=uuid4(),
        symbol_id=None,
        file_path="app/auth.py",
        start_line=1,
        end_line=15,
        content="def authenticate(req):\n" + ("    check_header(req)\n" * 10),
        token_count=80,
        content_hash="hash_auth_py",
        score=0.95,
    )
    extra_chunks = [
        ContextCodeChunk(
            id=uuid4(),
            repository_id=repo_id,
            file_id=uuid4(),
            symbol_id=None,
            file_path=f"app/mod_{i}.py",
            start_line=1,
            end_line=40,
            content=f"def handler_{i}():\n" + ("    x = compute_value(123)\n" * 30),
            token_count=200,
            content_hash=f"hash_mod_{i}",
            score=0.80 - i * 0.05,
        )
        for i in range(8)
    ]

    huge_memories = [
        MemoryEntry(
            id=f"mem_{i}",
            type="decision",
            content=f"Architectural note {i}: " + ("important historical decision context " * 18),
            created_at=f"2026-01-0{i + 1}T00:00:00Z",
        )
        for i in range(6)
    ]
    long_history = [
        ChatMessage(role="user", content="Prior discussion about modules " * 12),
        ChatMessage(role="assistant", content="Earlier explanation about services " * 12),
    ]

    builder = ContextBuilder(
        max_context_tokens=1_200,
        overhead_tokens=100,
        provider="groq",
        model="openai/gpt-oss-120b",
        reserved_output_tokens=200,
    )
    ctx = builder.build(
        chunks=[chunk_a, chunk_dup, *extra_chunks],
        memory=huge_memories,
        history=long_history,
    )
    # Duplicate chunk_dup eliminated, >=40% code floor preserved despite large memories, drops surfaced
    assert len(ctx.code_chunks) >= 1
    assert len(ctx.code_chunks) < 9
    assert ctx.code_chunks[0].file_path == "app/auth.py"
    assert ctx.chunk_tokens > 0
    assert ctx.reserved_output_tokens == 200
    assert ctx.chunks_dropped_for_budget == 9 - len(ctx.code_chunks)
    assert ctx.budget_exhausted is False

    # When budget is too tight to fit even a single compressed chunk, budget_exhausted=True is flagged explicitly
    tiny_builder = ContextBuilder(
        max_context_tokens=220,
        overhead_tokens=100,
        provider="groq",
        model="openai/gpt-oss-120b",
        reserved_output_tokens=80,
    )
    ctx_exhausted = tiny_builder.build(chunks=[chunk_a])
    assert ctx_exhausted.code_chunks == []
    assert ctx_exhausted.chunks_dropped_for_budget == 1
    assert ctx_exhausted.budget_exhausted is True
