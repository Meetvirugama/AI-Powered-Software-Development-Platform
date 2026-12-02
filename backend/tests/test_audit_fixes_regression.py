"""Regression tests for bugs identified in the e43f754..4a24add and PR #293 (29e51ce..f449705) code audits."""

from __future__ import annotations

import inspect
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from ai.agent.schemas import AgentEvidenceItem
from ai.agent.state import AgentState
from ai.agent.tools._source_resolution import _candidate_github_paths
from ai.agent.tools.read_file_range import _chunks_cover_span
from ai.embeddings.client import EmbeddingProfile
from ai.embeddings.service import EmbeddingService
from ai.retrieval.base import CodeChunk
from ai.retrieval.fusion import RRFFusion
from ai.retrieval.pipeline import RAGPipeline as RetrievalRAGPipeline
from ai.schemas.grounding import _EvidenceIndex
from indexer.incremental import IncrementalIndexer, _vec_to_pg_literal
from scanner.walker import FileWalker


@dataclass
class _StubChunk:
    start_line: int
    end_line: int


class _CountingProvider:
    provider_name = "stub"
    model_name = "stub-embed"
    embedding_dimensions = 4
    document_task_type = "RETRIEVAL_DOCUMENT"
    query_task_type = "CODE_RETRIEVAL_QUERY"

    def __init__(self) -> None:
        self._requests = 0
        self._retries = 0
        self._failures = 0
        self._rate_limit_hits = 0

    @property
    def profile(self) -> EmbeddingProfile:
        return EmbeddingProfile(
            provider="stub",
            model="stub-embed",
            dimensions=4,
            normalization=True,
            distance_metric="cosine",
            profile_version="v2",
            document_task_type="RETRIEVAL_DOCUMENT",
            query_task_type="CODE_RETRIEVAL_QUERY",
            active_task_type="RETRIEVAL_DOCUMENT",
        )

    @property
    def metrics(self) -> dict[str, int]:
        return {
            "requests": self._requests,
            "retries": self._retries,
            "failures": self._failures,
            "rate_limit_hits": self._rate_limit_hits,
        }

    def reset_metrics(self) -> None:
        self._requests = 0
        self._retries = 0
        self._failures = 0
        self._rate_limit_hits = 0

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self._requests += 1
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        self._requests += 1
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    async def embed(self, text: str) -> list[float]:
        self._requests += 1
        return [1.0, 0.0, 0.0, 0.0]


# ---------------------------------------------------------------------------
# 1. read_file_range._chunks_cover_span partial-coverage bug
# ---------------------------------------------------------------------------


def test_chunks_cover_span_rejects_partial_overlap() -> None:
    """A tiny 6-line chunk must NOT mark a 150-line request as covered."""
    chunks = [_StubChunk(start_line=10, end_line=15)]
    assert _chunks_cover_span(chunks, 1, 150) is False


def test_chunks_cover_span_rejects_large_missing_tail() -> None:
    """Covering lines 1..20 when lines 1..100 were requested must trigger fallback."""
    chunks = [_StubChunk(start_line=1, end_line=20)]
    assert _chunks_cover_span(chunks, 1, 100) is False


def test_chunks_cover_span_accepts_contiguous_and_blank_line_gaps() -> None:
    """Full span coverage (including minor blank-line gaps between chunks) is accepted."""
    chunks = [_StubChunk(start_line=1, end_line=40), _StubChunk(start_line=43, end_line=80)]
    assert _chunks_cover_span(chunks, 1, 80) is True
    assert _chunks_cover_span(chunks, 10, 70) is True


# ---------------------------------------------------------------------------
# 2. RRFFusion.deduplicate_chunks early-break provenance loss
# ---------------------------------------------------------------------------


def test_deduplicate_chunks_merges_provenance_even_when_top_n_reached() -> None:
    """Duplicates appearing after top_n unique items are collected must still merge signals."""
    repo_id = uuid4()
    file_id = uuid4()
    c1 = CodeChunk(
        id=uuid4(),
        repository_id=repo_id,
        file_id=file_id,
        symbol_id=None,
        content="def authenticate(user):\n    return True\n",
        start_line=1,
        end_line=2,
        token_count=8,
        content_hash="abc123",
        file_path="src/auth.py",
        score=0.9,
        vector_similarity=0.92,
        lexical_rank=None,
        importance_score=0.2,
    )
    c_other = CodeChunk(
        id=uuid4(),
        repository_id=repo_id,
        file_id=file_id,
        symbol_id=None,
        content="def unrelated():\n    pass\n",
        start_line=20,
        end_line=21,
        token_count=5,
        content_hash="def456",
        file_path="src/other.py",
        score=0.5,
    )
    c1_dup = CodeChunk(
        id=uuid4(),
        repository_id=repo_id,
        file_id=file_id,
        symbol_id=None,
        content="def authenticate(user):\n    return True\n",
        start_line=1,
        end_line=2,
        token_count=8,
        content_hash="abc123",
        file_path="src/auth.py",
        score=0.4,
        vector_similarity=None,
        lexical_rank=0.85,
        importance_score=0.75,
    )

    result = RRFFusion.deduplicate_chunks([c1, c_other, c1_dup], top_n=1)
    assert len(result) == 1
    assert result[0].vector_similarity == 0.92
    assert result[0].lexical_rank == 0.85
    assert result[0].importance_score == 0.75


# ---------------------------------------------------------------------------
# 3. EmbeddingService.reset_metrics() & no mock-name checks in production
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_embedding_service_reset_metrics_clears_provider_counts() -> None:
    """Calling reset_metrics() must not resurrect old provider counters via max()."""
    provider = _CountingProvider()
    svc = EmbeddingService(provider=provider, batch_size=2)

    await svc.embed_documents(["a", "b", "c"])
    assert svc.metrics["requests"] == 2

    svc.reset_metrics()
    assert svc.metrics["requests"] == 0
    assert svc.metrics["retries"] == 0
    assert svc.metrics["failures"] == 0


def test_production_modules_do_not_check_unittest_mock_types() -> None:
    """Production modules must not import unittest.mock or inspect MagicMock/AsyncMock names."""
    import ai.embeddings.service as emb_service_mod
    import ai.pipeline as pipeline_mod

    pipeline_src = inspect.getsource(pipeline_mod)
    emb_src = inspect.getsource(emb_service_mod)

    assert "unittest.mock" not in pipeline_src
    assert "AsyncMock" not in emb_src
    assert "MagicMock" not in emb_src


# ---------------------------------------------------------------------------
# 4. FileWalker logs symlinked directories
# ---------------------------------------------------------------------------


def test_walker_logs_warning_when_skipping_symlinked_directory(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Symlinked directories must be skipped AND logged with walker_skipped_symlink."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("x = 1\n", encoding="utf-8")

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
    os.symlink(outside, repo / "linked_dir")

    walker = FileWalker()
    with caplog.at_level(logging.WARNING, logger="scanner.walker"):
        files = walker.walk(str(repo))

    assert [f.path for f in files] == ["app.py"]
    assert any(rec.message == "walker_skipped_symlink" for rec in caplog.records)


# ---------------------------------------------------------------------------
# 5. _vec_to_pg_literal rejects NaN/Inf
# ---------------------------------------------------------------------------


def test_vec_to_pg_literal_rejects_nan_and_inf() -> None:
    """PostgreSQL vector literals cannot contain NaN or Infinity."""
    with pytest.raises(ValueError):
        _vec_to_pg_literal([0.1, float("nan"), 0.2])
    with pytest.raises(ValueError):
        _vec_to_pg_literal([0.1, float("inf"), 0.2])
    assert _vec_to_pg_literal([0.5, -0.5]) == "[0.5,-0.5]"


# ---------------------------------------------------------------------------
# 6. _load_reusable_chunk_vectors chunks large file_ids lists
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_load_reusable_chunk_vectors_chunks_in_clauses() -> None:
    """Large file_ids lists must be queried in bounded chunks (<=200) to avoid huge IN clauses."""
    calls: list[list[Any]] = []

    class _FakeSession:
        def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
            calls.append(list((params or {}).get("file_ids", [])))
            res = MagicMock()
            res.fetchall.return_value = []
            return res

    indexer = IncrementalIndexer(db_session=_FakeSession())
    file_ids = [uuid4() for _ in range(450)]
    await indexer._load_reusable_chunk_vectors(
        session=_FakeSession(),
        repository_id=uuid4(),
        file_ids=file_ids,
        expected_dim=4,
        embedding_model_name="m",
        prof_version="v2",
    )

    assert len(calls) == 3
    assert [len(c) for c in calls] == [200, 200, 50]


# ---------------------------------------------------------------------------
# 7. _candidate_github_paths produces deduplicated ordered candidates
# ---------------------------------------------------------------------------


def test_candidate_github_paths_strips_repo_prefix_cleanly() -> None:
    repo = MagicMock(name="repo")
    repo.name = "my-repo"
    assert _candidate_github_paths("my-repo/src/app.py", repo) == [
        "my-repo/src/app.py",
        "src/app.py",
    ]


# ---------------------------------------------------------------------------
# 8. PR #293: _EvidenceIndex.match must not cross-match subdirectory on exact path miss
# ---------------------------------------------------------------------------


def test_evidence_index_exact_path_does_not_fall_through_to_subdirectory() -> None:
    """When root 'app.py' is in evidence (lines 1..20), citing 'app.py:55-60' must NOT match 'sub/app.py:50-80'."""
    chunks = [
        {"file_path": "app.py", "start_line": 1, "end_line": 20},
        {"file_path": "sub/app.py", "start_line": 50, "end_line": 80},
    ]
    index = _EvidenceIndex.from_chunks(chunks)
    path_matched, span_overlapped, overlapping = index.match("app.py", 55, 60)
    assert path_matched is True
    assert span_overlapped is False
    assert overlapping == []


# ---------------------------------------------------------------------------
# 9. PR #293: AgentState.add_evidence UTF-8 byte cap & duplicate-span collision
# ---------------------------------------------------------------------------


def test_agent_state_truncation_respects_utf8_byte_budget() -> None:
    """Single long multibyte UTF-8 line must not exceed max_evidence_bytes after truncation."""
    repo_id = uuid4()
    max_bytes = 400
    state = AgentState(
        request_id="req-utf8",
        repository_id=repo_id,
        question="test",
        max_evidence_bytes=max_bytes,
    )
    multibyte_line = "é" * 500  # 1000 UTF-8 bytes
    item = AgentEvidenceItem(
        repository_id=str(repo_id),
        source_type="file_read",
        file_path="src/i18n.py",
        start_line=1,
        end_line=1,
        content=multibyte_line,
    )
    state.add_evidence([item])
    assert len(state.evidence) == 1
    assert len(state.evidence[0].content.encode("utf-8")) <= max_bytes


def test_agent_state_truncation_does_not_duplicate_existing_span() -> None:
    """Truncating a larger span down to an already-stored span must not create duplicate entries."""
    repo_id = uuid4()
    state = AgentState(
        request_id="req-dup",
        repository_id=repo_id,
        question="test",
        max_evidence_bytes=420,
    )
    existing = AgentEvidenceItem(
        repository_id=str(repo_id),
        source_type="file_read",
        file_path="src/app.py",
        start_line=1,
        end_line=2,
        content="line1\nline2",
    )
    state.add_evidence([existing])

    # Second item starts at line 1..50, will truncate down to 2 lines (1..2) which already exists!
    long_line = "x" * 160
    incoming = AgentEvidenceItem(
        repository_id=str(repo_id),
        source_type="file_read",
        file_path="src/app.py",
        start_line=1,
        end_line=50,
        content=f"{long_line}\n{long_line}\n{long_line}\n{long_line}",
    )
    state.add_evidence([incoming])
    spans = [(e.file_path, e.start_line, e.end_line) for e in state.evidence]
    assert len(spans) == len(set(spans))


# ---------------------------------------------------------------------------
# 10. PR #293: RetrievalRAGPipeline.chat zero-match sets status='no_match'
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_retrieval_rag_pipeline_zero_chunks_returns_no_match_status() -> None:
    """Zero retrieved chunks must return status='no_match', not status='completed' with empty sources."""
    vec = AsyncMock()
    vec.retrieve.return_value = []
    lex = AsyncMock()
    lex.retrieve.return_value = []
    pipe = RetrievalRAGPipeline(vector_retriever=vec, lexical_retriever=lex)

    ans = await pipe.chat("where is auth?", uuid4())
    assert ans.sources == []
    assert ans.confidence == "low"
    assert ans.status == "no_match"
