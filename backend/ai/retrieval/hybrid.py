"""
Hybrid Retriever — Concurrent Vector + Lexical Search with RRF, Graph Expansion, Redis Caching, and Cross-Encoder Reranking.
Owner: Meet — W1-12

Integrates:
1. VectorRetriever (pgvector cosine similarity with adaptive HNSW ef_search)
2. LexicalRetriever (PostgreSQL code-aware full-text search)
3. RRFFusion (Adaptive Reciprocal Rank Fusion with intent-directed weights)
4. Bounded SymbolGraphExpander (1-hop symbol relationship graph expansion)
5. RetrievalResultCache (Asynchronous Redis result caching with generation invalidation)
6. Optional CrossEncoderReranker (MiniLM cross-encoder joint scoring)
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import Any, Self
from uuid import UUID

from app.core.stage_metrics import PipelinePerformanceTracker

from .base import CodeChunk, RepositoryIndexUnavailableError, RetrievalUnavailableError, Retriever
from .cache import RetrievalResultCache
from .cache_keys import DB_GUARDED_CACHE_SCOPE, build_retrieval_cache_key
from .fusion import RRFFusion
from .graph_expansion import SymbolGraphExpander
from .index_state import (
    RepositoryIndexState,
    StateReaderFn,
    load_repository_index_state,
    require_ready,
    require_same_ready_state,
    tag_chunks_with_index_state,
    verify_chunks_index_state,
)
from .reranker import CrossEncoderReranker
from .vector import resolve_hnsw_profile

logger = logging.getLogger(__name__)

__all__ = ["HybridRetriever", "RepositoryIndexUnavailableError", "RetrievalUnavailableError"]


class HybridRetriever(Retriever):
    """
    Production hybrid retriever combining vector similarity, lexical full-text search,
    symbol graph expansion, Redis result caching, and cross-encoder reranking.
    """

    _DEFAULT_CANDIDATE_TOP_K: int = 30
    _DEFAULT_FINAL_TOP_K: int = 8

    def __init__(
        self,
        vector_retriever: Retriever | None = None,
        lexical_retriever: Retriever | None = None,
        fusion: RRFFusion | None = None,
        reranker: CrossEncoderReranker | None = None,
        graph_expander: SymbolGraphExpander | None = None,
        cache: RetrievalResultCache | None = None,
        vector_top_k: int = _DEFAULT_CANDIDATE_TOP_K,
        lexical_top_k: int = _DEFAULT_CANDIDATE_TOP_K,
        state_reader: StateReaderFn | None = None,
        require_state_reader: bool = False,
    ) -> None:
        self._vector_retriever = vector_retriever
        self._lexical_retriever = lexical_retriever
        self._fusion = fusion or RRFFusion()
        self._reranker = reranker
        self._graph_expander = graph_expander
        self._cache = cache
        self._vector_top_k = vector_top_k
        self._lexical_top_k = lexical_top_k
        self._state_reader = state_reader
        self._require_state_reader = bool(require_state_reader)
        self.last_metrics: dict[str, Any] = {}

    @property
    def vector_retriever(self) -> Retriever | None:
        """Configured vector search retriever."""
        return self._vector_retriever

    @property
    def lexical_retriever(self) -> Retriever | None:
        """Configured lexical search retriever."""
        return self._lexical_retriever

    @property
    def reranker(self) -> CrossEncoderReranker | None:
        """Optional cross-encoder reranker."""
        return self._reranker

    @property
    def graph_expander(self) -> SymbolGraphExpander | None:
        """Optional symbol-graph expander."""
        return self._graph_expander

    @property
    def cache(self) -> RetrievalResultCache | None:
        """Optional Redis result cache."""
        return self._cache

    async def retrieve(
        self,
        query: str,
        repository_id: UUID | str,
        top_k: int = _DEFAULT_FINAL_TOP_K,
        index_generation: int | str = 0,
        query_intent: str | None = None,
    ) -> list[CodeChunk]:
        """
        Execute concurrent hybrid retrieval with caching, intent routing, graph expansion,
        and optional reranking.
        """
        if not query or not query.strip() or top_k <= 0:
            return []

        repo_uuid = (
            repository_id
            if isinstance(repository_id, UUID)
            else UUID(str(repository_id))
        )

        # Step 1: Detect query intent
        intent = query_intent or self._fusion.detect_query_intent(query)

        perf = PipelinePerformanceTracker(
            "hybrid_retrieval",
            slow_thresholds_ms={"vector_latency_ms": 1500.0, "lexical_latency_ms": 1500.0, "total_ms": 2500.0},
        )
        perf.set_meta("repo_id", str(repo_uuid))
        perf.set_meta("intent", str(intent))
        perf.set_meta("cache_hit", False)

        # Step 2: Enforce authoritative index state (when guarded) & check cache
        expected_state: RepositoryIndexState | None = None
        if self._state_reader is None:
            if self._require_state_reader:
                raise RepositoryIndexUnavailableError(
                    "Repository index state reader is not configured.",
                    reason="state_unavailable",
                    repo_id=str(repo_uuid),
                )
        else:
            loaded_state = await load_repository_index_state(None, repo_uuid, reader=self._state_reader)
            expected_state = require_ready(loaded_state, repo_uuid)
            if index_generation not in (0, "0", None, "") and str(index_generation) != expected_state.active_index_generation:
                raise RepositoryIndexUnavailableError(
                    "Requested index generation does not match active repository generation.",
                    reason="index_changed",
                    repo_id=str(repo_uuid),
                    sync_status=expected_state.sync_status,
                    expected_generation=str(index_generation),
                    actual_generation=expected_state.active_index_generation,
                )
            perf.set_meta("index_generation", expected_state.active_index_generation)
            if expected_state.source_revision:
                perf.set_meta("source_revision", expected_state.source_revision)

        if expected_state is not None:
            effective_index_gen: int | str = expected_state.active_index_generation or ""
            cache_scope = DB_GUARDED_CACHE_SCOPE
        else:
            effective_index_gen = index_generation
            if (effective_index_gen == 0 or effective_index_gen == "0") and self._cache is not None:
                from .cache_keys import get_repository_index_version_async
                get_client_fn = getattr(self._cache, "_get_client", None)
                client = get_client_fn() if callable(get_client_fn) else None
                effective_index_gen = await get_repository_index_version_async(repo_uuid, client)
            cache_scope = "default"

        cache_key = build_retrieval_cache_key(
            query=query,
            repository_id=repo_uuid,
            index_generation=effective_index_gen,
            intent=str(intent),
            top_k=top_k,
            vector_top_k=self._vector_top_k,
            lexical_top_k=self._lexical_top_k,
            scope=cache_scope,
        )

        if self._cache is not None:
            t_cache0 = time.perf_counter()
            cached_results = await self._cache.get(cache_key)
            perf.record_stage("cache_lookup_ms", (time.perf_counter() - t_cache0) * 1000.0)
            if cached_results is not None:
                if expected_state is not None:
                    if not isinstance(cached_results, list) or not verify_chunks_index_state(
                        cached_results, expected_state, require_generation_tag=True
                    ):
                        logger.warning(
                            "hybrid_retrieval_cache_entry_rejected",
                            extra={"repo_id": str(repo_uuid), "key": cache_key},
                        )
                        cached_results = None
                    else:
                        fresh_state = await load_repository_index_state(
                            None, repo_uuid, reader=self._state_reader
                        )
                        require_same_ready_state(expected_state, fresh_state)
                if cached_results is not None:
                    perf.set_meta("cache_hit", True)
                    perf.increment("final_count", len(cached_results))
                    self.last_metrics = perf.log_summary(event_name="hybrid_retrieval_metrics", debug_only=True)
                    logger.debug(
                        "hybrid_retrieval_cache_hit",
                        extra={"repo_id": str(repo_uuid), "key": cache_key, "count": len(cached_results)},
                    )
                    return cached_results

        # Step 3: Run vector and lexical retrieval concurrently (timed independently)
        vector_chunks: list[CodeChunk] = []
        lexical_chunks: list[CodeChunk] = []
        vector_failed = False
        lexical_failed = False
        vector_exc: Exception | None = None
        lexical_exc: Exception | None = None
        vector_err_str: str | None = None
        lexical_err_str: str | None = None

        async def _timed_coro(stage: str, coro: Any) -> Any:
            t0 = time.perf_counter()
            try:
                return await coro
            finally:
                perf.record_stage(stage, (time.perf_counter() - t0) * 1000.0)

        tasks = []
        if self._vector_retriever is not None:
            # Check if vector_retriever supports profile/query_intent
            vec_sig = inspect.signature(self._vector_retriever.retrieve)
            vec_kwargs: dict[str, Any] = {
                "query": query,
                "repository_id": repo_uuid,
                "top_k": self._vector_top_k,
            }
            if "query_intent" in vec_sig.parameters:
                vec_kwargs["query_intent"] = str(intent)
            if "profile" in vec_sig.parameters:
                vec_kwargs["profile"] = resolve_hnsw_profile(str(intent))

            tasks.append(("vector", _timed_coro("vector_latency_ms", self._vector_retriever.retrieve(**vec_kwargs))))
        else:
            vector_failed = True
            vector_err_str = "Vector retriever not configured."

        if self._lexical_retriever is not None:
            tasks.append(
                (
                    "lexical",
                    _timed_coro(
                        "lexical_latency_ms",
                        self._lexical_retriever.retrieve(
                            query=query,
                            repository_id=repo_uuid,
                            top_k=self._lexical_top_k,
                        ),
                    ),
                )
            )
        else:
            lexical_failed = True
            lexical_err_str = "Lexical retriever not configured."

        if tasks:
            results = await asyncio.gather(*(t[1] for t in tasks), return_exceptions=True)
            for (kind, _), res in zip(tasks, results):
                if isinstance(res, RepositoryIndexUnavailableError):
                    raise res
                if kind == "vector":
                    if isinstance(res, Exception):
                        vector_failed = True
                        vector_exc = res
                        vector_err_str = str(res)
                        logger.error(
                            "hybrid_retrieval_vector_failed",
                            extra={"error": vector_err_str, "repo_id": str(repo_uuid)},
                        )
                    else:
                        vector_chunks = res or []
                elif kind == "lexical":
                    if isinstance(res, Exception):
                        lexical_failed = True
                        lexical_exc = res
                        lexical_err_str = str(res)
                        logger.error(
                            "hybrid_retrieval_lexical_failed",
                            extra={"error": lexical_err_str, "repo_id": str(repo_uuid)},
                        )
                    else:
                        lexical_chunks = res or []

        perf.increment("vector_count", len(vector_chunks))
        perf.increment("lexical_count", len(lexical_chunks))

        # If both retrievers failed, this is an infrastructure outage, NOT zero matching code.
        if vector_failed and lexical_failed:
            perf.set_meta("all_sources_failed", True)
            self.last_metrics = perf.snapshot()
            logger.error(
                "hybrid_retrieval_all_sources_failed",
                extra={
                    "repo_id": str(repo_uuid),
                    "vector_error": vector_err_str,
                    "lexical_error": lexical_err_str,
                },
            )
            raise RetrievalUnavailableError(
                message=f"Hybrid retrieval failed for repo {repo_uuid}: both vector and lexical search failed.",
                vector_error=vector_exc,
                lexical_error=lexical_exc,
                repo_id=str(repo_uuid),
            )

        fallback_used = vector_failed or lexical_failed
        perf.set_meta("fallback_used", fallback_used)
        if fallback_used:
            surviving = "lexical" if vector_failed else "vector"
            failed_source = "vector" if vector_failed else "lexical"
            logger.warning(
                "hybrid_retrieval_fallback_active",
                extra={
                    "repo_id": str(repo_uuid),
                    "failed_source": failed_source,
                    "surviving_source": surviving,
                    "vector_error": vector_err_str,
                    "lexical_error": lexical_err_str,
                },
            )

        # Legitimate empty result: at least one source succeeded without error, but 0 matches were found.
        if not vector_chunks and not lexical_chunks:
            if expected_state is not None:
                fresh_state = await load_repository_index_state(None, repo_uuid, reader=self._state_reader)
                require_same_ready_state(expected_state, fresh_state)
            self.last_metrics = perf.log_summary(event_name="hybrid_retrieval_metrics", debug_only=True)
            logger.debug(
                "hybrid_retrieval_empty",
                extra={
                    "repo_id": str(repo_uuid),
                    "vector_status": "failed" if vector_failed else "success",
                    "lexical_status": "failed" if lexical_failed else "success",
                    "fallback_used": fallback_used,
                },
            )
            return []

        candidate_n = max(top_k, self._DEFAULT_CANDIDATE_TOP_K)

        # Step 4: Initial Reciprocal Rank Fusion
        with perf.measure("fusion_latency_ms"):
            fused = self._fusion.fuse_adaptive(
                query,
                vector_chunks,
                lexical_chunks,
                top_n=candidate_n,
            )

        if not fused:
            if expected_state is not None:
                fresh_state = await load_repository_index_state(None, repo_uuid, reader=self._state_reader)
                require_same_ready_state(expected_state, fresh_state)
            self.last_metrics = perf.log_summary(event_name="hybrid_retrieval_metrics", debug_only=True)
            return []

        # Step 5: Bounded Symbol-Graph Expansion
        if self._graph_expander is not None:
            with perf.measure("graph_expansion_ms"):
                try:
                    graph_chunks = await self._graph_expander.expand(
                        candidates=fused,
                        repository_id=repo_uuid,
                        intent=str(intent),
                    )
                    if graph_chunks:
                        fused = self._fusion.fuse_adaptive(
                            query,
                            vector_chunks,
                            lexical_chunks,
                            graph_results=graph_chunks,
                            top_n=candidate_n,
                        )
                except RepositoryIndexUnavailableError:
                    raise
                except Exception as graph_exc:  # noqa: BLE001
                    logger.warning(
                        "hybrid_retrieval_graph_expansion_error",
                        extra={"repo_id": str(repo_uuid), "error": str(graph_exc)},
                    )

        perf.increment("fused_count", len(fused))

        # Step 6: Deduplicate overlapping/identical chunks and optionally rerank
        pre_dedup_count = len(fused)
        deduped_fused = self._fusion.deduplicate_chunks(fused)
        dedup_removed = max(0, pre_dedup_count - len(deduped_fused))
        perf.increment("dedup_removed", dedup_removed)

        final_results: list[CodeChunk]
        rerank_failed = False
        if self._reranker is not None:
            with perf.measure("rerank_latency_ms"):
                try:
                    final_results = await asyncio.to_thread(
                        self._reranker.rerank,
                        query=query,
                        candidates=deduped_fused,
                        top_n=top_k,
                    )
                except RepositoryIndexUnavailableError:
                    raise
                except Exception as rerank_exc:  # noqa: BLE001
                    # The reranker is an optional precision step (e.g. ONNX session or model download
                    # failure); it must never turn a successful retrieval into a failed chat request.
                    rerank_failed = True
                    logger.warning(
                        "hybrid_retrieval_rerank_failed_using_fused_order",
                        extra={"repo_id": str(repo_uuid), "error": str(rerank_exc)},
                    )
                    final_results = deduped_fused[:top_k]
        else:
            final_results = deduped_fused[:top_k]

        if expected_state is not None:
            fresh_state = await load_repository_index_state(None, repo_uuid, reader=self._state_reader)
            require_same_ready_state(expected_state, fresh_state)
            final_results = tag_chunks_with_index_state(final_results, expected_state)

        # Step 7: Store Final Results in Cache (never cache empty, degraded fallback, or failed rerank results)
        has_incomplete = any(
            isinstance(getattr(c, "metadata", None), dict) and c.metadata.get("incomplete")
            for c in final_results
        )
        if self._cache is not None and final_results and not fallback_used and not rerank_failed and not has_incomplete:
            with perf.measure("cache_write_ms"):
                await self._cache.set(cache_key, final_results)

        perf.increment("final_count", len(final_results))
        self.last_metrics = perf.log_summary(event_name="hybrid_retrieval_metrics", debug_only=True)
        return final_results

    async def aclose(self) -> None:
        """Close child retriever resources safely."""
        first_err: Exception | None = None
        for retriever in (self._vector_retriever, self._lexical_retriever):
            if retriever is not None and hasattr(retriever, "aclose") and callable(retriever.aclose):
                try:
                    await retriever.aclose()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("hybrid_retriever_child_close_error", extra={"error": str(exc)})
                    if first_err is None:
                        first_err = exc
        if first_err is not None:
            raise first_err

    async def __aenter__(self: Self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        await self.aclose()
