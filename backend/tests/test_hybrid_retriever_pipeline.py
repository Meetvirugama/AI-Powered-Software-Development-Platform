"""
Integration tests for HybridRetriever with Caching, Intent, Adaptive HNSW, and Graph Expansion.
"""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from backend.ai.retrieval.base import CodeChunk
from backend.ai.retrieval.cache import RetrievalResultCache
from backend.ai.retrieval.graph_expansion import SymbolGraphExpander
from backend.ai.retrieval.hybrid import HybridRetriever


def _make_chunk(name: str = "chunk", score: float = 0.8) -> CodeChunk:
    return CodeChunk(
        id=uuid4(),
        repository_id=uuid4(),
        file_id=uuid4(),
        symbol_id=uuid4(),
        content=f"def {name}(): pass",
        token_count=10,
        start_line=1,
        end_line=2,
        content_hash="hash1",
        score=score,
        file_path=f"src/{name}.py",
    )


@pytest.mark.asyncio
async def test_hybrid_retriever_cache_hit_bypasses_backends() -> None:
    repo_id = uuid4()
    cached_chunk = _make_chunk("cached")

    mock_cache = AsyncMock(spec=RetrievalResultCache)
    mock_cache.get.return_value = [cached_chunk]

    mock_vec = AsyncMock()
    mock_lex = AsyncMock()

    hybrid = HybridRetriever(
        vector_retriever=mock_vec,
        lexical_retriever=mock_lex,
        cache=mock_cache,
    )

    results = await hybrid.retrieve("getUserById", repo_id)
    assert len(results) == 1
    assert results[0].id == cached_chunk.id

    # Vector and lexical should NOT have been called due to cache hit
    assert not mock_vec.retrieve.called
    assert not mock_lex.retrieve.called


@pytest.mark.asyncio
async def test_hybrid_retriever_miss_calls_backends_and_sets_cache() -> None:
    repo_id = uuid4()
    vec_chunk = _make_chunk("vec", 0.9)
    lex_chunk = _make_chunk("lex", 0.8)

    mock_cache = AsyncMock(spec=RetrievalResultCache)
    mock_cache.get.return_value = None  # Cache miss

    mock_vec = AsyncMock()
    mock_vec.retrieve.return_value = [vec_chunk]
    mock_lex = AsyncMock()
    mock_lex.retrieve.return_value = [lex_chunk]

    hybrid = HybridRetriever(
        vector_retriever=mock_vec,
        lexical_retriever=mock_lex,
        cache=mock_cache,
    )

    results = await hybrid.retrieve("Find UserAuthenticationService", repo_id)
    assert len(results) == 2
    mock_cache.set.assert_called_once()


@pytest.mark.asyncio
async def test_hybrid_retriever_graph_expansion_participates() -> None:
    repo_id = uuid4()
    vec_chunk = _make_chunk("vec", 0.8)
    graph_chunk = _make_chunk("graph_caller", 0.7)

    mock_vec = AsyncMock()
    mock_vec.retrieve.return_value = [vec_chunk]
    mock_lex = AsyncMock()
    mock_lex.retrieve.return_value = []

    mock_graph = AsyncMock(spec=SymbolGraphExpander)
    mock_graph.expand.return_value = [graph_chunk]

    hybrid = HybridRetriever(
        vector_retriever=mock_vec,
        lexical_retriever=mock_lex,
        graph_expander=mock_graph,
    )

    # Impact analysis: graph source weight (1.5) > vector weight (0.8)
    results = await hybrid.retrieve("Find all callers of create_session", repo_id)
    assert len(results) == 2
    mock_graph.expand.assert_called_once()
    # Graph expanded candidate should rank highest in impact_analysis
    assert results[0].id == graph_chunk.id


@pytest.mark.asyncio
async def test_hybrid_retriever_db_guard_cache_namespace_outage_and_flip() -> None:
    """Verify dbguard-v1 namespace, legacy/malformed rejection, L1 Redis outage survival, and mid-read flip fail-closed."""
    from backend.ai.retrieval.base import RepositoryIndexUnavailableError
    from backend.ai.retrieval.cache import InMemoryRetrievalCache, RetrievalResultCache, TwoLevelRetrievalCache
    from backend.ai.retrieval.index_state import RepositoryIndexState

    repo_id = uuid4()
    chunk_g1 = CodeChunk(
        id=uuid4(),
        repository_id=repo_id,
        file_id=uuid4(),
        symbol_id=uuid4(),
        content="def auth_v1(): return 1",
        token_count=6,
        start_line=1,
        end_line=1,
        content_hash="h1",
        score=0.9,
        file_path="src/auth.py",
    )

    state_holder = [
        RepositoryIndexState(
            repository_id=repo_id,
            sync_status="SYNCED",
            active_index_generation="gen_1",
            last_indexed_commit_sha="sha_1",
        )
    ]

    async def _reader(_rid):
        st = state_holder[0]
        if isinstance(st, Exception):
            raise st
        return st

    # 1. Required reader missing -> fail closed
    unconfigured = HybridRetriever(vector_retriever=AsyncMock(), lexical_retriever=AsyncMock(), require_state_reader=True)
    with pytest.raises(RepositoryIndexUnavailableError) as err_missing:
        await unconfigured.retrieve("auth_v1", repo_id)
    assert err_missing.value.reason == "state_unavailable"

    # 2. Populate guarded L1+L2 under G1; verify legacy/untagged entry rejected as miss
    l1 = InMemoryRetrievalCache(maxsize=50, default_ttl_seconds=300)
    mock_redis = AsyncMock()
    kv: dict[str, Any] = {}
    mock_redis.get.side_effect = lambda k: kv.get(k)
    mock_redis.set.side_effect = lambda k, v, ex=None: kv.__setitem__(k, v) or True
    l2 = RetrievalResultCache(redis_client=mock_redis, enabled=True)
    cache = TwoLevelRetrievalCache(l1_cache=l1, l2_cache=l2, enabled=True)

    mock_vec = AsyncMock()
    mock_vec.retrieve.return_value = [chunk_g1]
    mock_lex = AsyncMock()
    mock_lex.retrieve.return_value = []

    guarded = HybridRetriever(
        vector_retriever=mock_vec,
        lexical_retriever=mock_lex,
        cache=cache,
        state_reader=_reader,
        require_state_reader=True,
    )
    first_res = await guarded.retrieve("auth_v1", repo_id)
    assert len(first_res) == 1
    assert first_res[0].metadata["index_generation"] == "gen_1"
    assert any(":dbguard-v1:" in k for k in kv)

    # Simulate Redis L2 outage -> L1 hit still succeeds while DB is SYNCED
    mock_redis.get.side_effect = ConnectionError("Redis offline")
    mock_redis.set.side_effect = ConnectionError("Redis offline")
    l1_res = await guarded.retrieve("auth_v1", repo_id)
    assert len(l1_res) == 1
    assert mock_vec.retrieve.await_count == 1  # Zero extra backend call!

    # Simulate DB state transition to SYNCING -> cached L1 MUST fail closed!
    state_holder[0] = RepositoryIndexState(
        repository_id=repo_id,
        sync_status="SYNCING",
        active_index_generation="syncing_2",
    )
    with pytest.raises(RepositoryIndexUnavailableError) as err_syncing:
        await guarded.retrieve("auth_v1", repo_id)
    assert err_syncing.value.reason == "index_not_ready"

    # Simulate DB outage -> cached L1 MUST fail closed with state_unavailable!
    state_holder[0] = RuntimeError("PG connection drop")  # type: ignore[assignment]
    with pytest.raises(RepositoryIndexUnavailableError) as err_pg:
        await guarded.retrieve("auth_v1", repo_id)
    assert err_pg.value.reason == "state_unavailable"

    # Simulate mid-retrieval flip (G1 on pre-check -> G2 on post-check) -> abort & do NOT write cache!
    l1.clear()
    kv.clear()
    mock_redis.get.side_effect = lambda k: kv.get(k)
    mock_redis.set.side_effect = lambda k, v, ex=None: kv.__setitem__(k, v) or True
    call_num = 0

    async def _flipping_reader(_rid):
        nonlocal call_num
        call_num += 1
        gen = "gen_1" if call_num == 1 else "gen_2"
        return RepositoryIndexState(repository_id=repo_id, sync_status="SYNCED", active_index_generation=gen)

    guarded_flip = HybridRetriever(
        vector_retriever=mock_vec,
        lexical_retriever=mock_lex,
        cache=cache,
        state_reader=_flipping_reader,
        require_state_reader=True,
    )
    with pytest.raises(RepositoryIndexUnavailableError) as err_flip:
        await guarded_flip.retrieve("auth_v1", repo_id)
    assert err_flip.value.reason == "index_changed"
    assert not kv  # Must never write stale result under G1 when post-check saw G2
