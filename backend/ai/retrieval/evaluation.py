"""
Retrieval evaluation metrics and benchmark suite (R07).
Owner: Meet — W1-12

Computes:
- Recall@5, 10, 20, 30
- Mean Reciprocal Rank (MRR)
- nDCG@5, 8, 10
- Precision@1, 5
- Latency percentiles: P50, P95, P99
"""

from __future__ import annotations

import dataclasses
import hashlib
import inspect
import json
import math
import subprocess
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import UUID, uuid4

from .base import CodeChunk, RepositoryIndexUnavailableError, Retriever

__all__ = [
    "RETRIEVAL_BENCHMARK_DATASET",
    "BenchmarkQuery",
    "CaseEvidenceResult",
    "EvidenceCase",
    "EvidenceClaim",
    "EvidenceEvaluationReport",
    "EvidenceRequirementGroup",
    "EvidenceTarget",
    "EvaluationReport",
    "PinnedSourceLoader",
    "compute_latency_percentiles",
    "compute_mrr",
    "compute_ndcg_at_k",
    "compute_precision_at_k",
    "compute_recall_at_k",
    "covered_line_count",
    "evaluate_evidence_pipeline",
    "evaluate_retriever",
    "intervals_cover_span",
    "load_evidence_cases",
    "merge_line_intervals",
    "normalize_evidence_path",
    "normalize_lf_sha256",
    "score_evidence_groups",
    "validate_evidence_corpus",
    "verify_evidence_chunks_provenance",
]


@dataclass
class BenchmarkQuery:
    """A ground-truth query for retrieval benchmarking."""

    id: str
    query: str
    intent: str
    category: str
    expected_files: list[str] = field(default_factory=list)
    expected_symbols: list[str] = field(default_factory=list)
    expected_chunk_ids: list[str] = field(default_factory=list)
    relevance_grades: dict[str, int] = field(default_factory=dict)  # target -> grade (1..3)
    notes: str = ""


@dataclass
class EvaluationReport:
    """Aggregated retrieval benchmark report."""

    total_queries: int
    recall_at_5: float
    recall_at_10: float
    recall_at_20: float
    recall_at_30: float
    mrr: float
    ndcg_at_5: float
    ndcg_at_8: float
    ndcg_at_10: float
    precision_at_1: float
    precision_at_5: float
    p50_latency_ms: float
    p95_latency_ms: float
    p99_latency_ms: float
    per_intent_metrics: dict[str, dict[str, float]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def compute_recall_at_k(retrieved: list[str], relevant: set[str], k: int) -> float:
    """Recall@K = |retrieved[:k] ∩ relevant| / |relevant|."""
    if not relevant or k <= 0:
        return 0.0
    top_k_set = set(retrieved[:k])
    return len(top_k_set & relevant) / float(len(relevant))


def compute_precision_at_k(retrieved: list[str], relevant: set[str], k: int) -> float:
    """Precision@K = |retrieved[:k] ∩ relevant| / k."""
    if k <= 0:
        return 0.0
    top_k_set = set(retrieved[:k])
    return len(top_k_set & relevant) / float(k)


def compute_mrr(retrieved: list[str], relevant: set[str]) -> float:
    """Mean Reciprocal Rank = 1 / first_relevant_rank (1-based), or 0.0 if not found."""
    if not relevant:
        return 0.0
    for rank, item in enumerate(retrieved, start=1):
        if item in relevant:
            return 1.0 / float(rank)
    return 0.0


def compute_ndcg_at_k(
    retrieved: list[str],
    relevance_grades: dict[str, int],
    k: int,
) -> float:
    """
    Normalized Discounted Cumulative Gain (nDCG@K).
    Uses standard graded relevance formula:
    DCG = Σ (2^rel_i - 1) / log2(i + 1)
    """
    if k <= 0 or not relevance_grades:
        return 0.0

    dcg = 0.0
    for i, item in enumerate(retrieved[:k], start=1):
        grade = relevance_grades.get(item, 0)
        if grade > 0:
            dcg += (2.0**grade - 1.0) / math.log2(i + 1)

    # Ideal DCG (sorted descending by grade)
    ideal_grades = sorted(relevance_grades.values(), reverse=True)[:k]
    idcg = sum(
        (2.0**g - 1.0) / math.log2(i + 1)
        for i, g in enumerate(ideal_grades, start=1)
    )

    if idcg <= 0.0:
        return 0.0
    return min(1.0, dcg / idcg)


def compute_latency_percentiles(latencies_ms: list[float]) -> dict[str, float]:
    """Compute P50, P95, and P99 latency percentiles in milliseconds."""
    if not latencies_ms:
        return {"p50": 0.0, "p95": 0.0, "p99": 0.0}

    sorted_lats = sorted(latencies_ms)
    n = len(sorted_lats)

    def percentile(p: float) -> float:
        idx = math.ceil((p / 100.0) * n) - 1
        return sorted_lats[max(0, min(idx, n - 1))]

    return {
        "p50": round(percentile(50), 2),
        "p95": round(percentile(95), 2),
        "p99": round(percentile(99), 2),
    }


# Representative 150+ benchmark query dataset covering all 10 categories
_CATEGORIES = [
    ("exact_symbol", "exact_symbol", [
        ("Where is UserRepository defined?", ["backend/app/repositories/user_repository.py"], ["UserRepository"]),
        ("Find UserAuthenticationService", ["backend/app/core/auth.py"], ["UserAuthenticationService"]),
        ("Where is JWTMiddleware implemented?", ["backend/app/core/auth.py"], ["JWTMiddleware"]),
        ("Find hash_password implementation", ["backend/app/core/security.py"], ["hash_password"]),
        ("Where is CodeChunk defined?", ["backend/ai/retrieval/base.py"], ["CodeChunk"]),
        ("Find VectorRetriever class", ["backend/ai/retrieval/vector.py"], ["VectorRetriever"]),
        ("Where is LexicalRetriever defined?", ["backend/ai/retrieval/lexical.py"], ["LexicalRetriever"]),
        ("Find SymbolGraphExpander", ["backend/ai/retrieval/graph_expansion.py"], ["SymbolGraphExpander"]),
        ("Where is RRFFusion defined?", ["backend/ai/retrieval/fusion.py"], ["RRFFusion"]),
        ("Find RetrievalResultCache", ["backend/ai/retrieval/cache.py"], ["RetrievalResultCache"]),
        ("Where is CrossEncoderReranker defined?", ["backend/ai/retrieval/reranker.py"], ["CrossEncoderReranker"]),
        ("Find IncrementalIndexer", ["backend/indexer/incremental.py"], ["IncrementalIndexer"]),
        ("Where is create_access_token defined?", ["backend/app/core/security.py"], ["create_access_token"]),
        ("Find verify_token method", ["backend/app/core/security.py"], ["verify_token"]),
        ("Where is build_retrieval_cache_key implemented?", ["backend/ai/retrieval/cache_keys.py"], ["build_retrieval_cache_key"]),
    ]),
    ("path_lookup", "path_lookup", [
        ("Open backend/app/api/v1/auth.py", ["backend/app/api/v1/auth.py"], []),
        ("Open backend/ai/retrieval/vector.py", ["backend/ai/retrieval/vector.py"], []),
        ("Open backend/app/repositories/user_repository.py", ["backend/app/repositories/user_repository.py"], []),
        ("Open backend/app/core/config.py", ["backend/app/core/config.py"], []),
        ("Open backend/indexer/incremental.py", ["backend/indexer/incremental.py"], []),
        ("Open backend/app/core/auth.py", ["backend/app/core/auth.py"], []),
        ("Open backend/ai/retrieval/hybrid.py", ["backend/ai/retrieval/hybrid.py"], []),
        ("Open backend/ai/retrieval/fusion.py", ["backend/ai/retrieval/fusion.py"], []),
        ("Open backend/ai/retrieval/cache.py", ["backend/ai/retrieval/cache.py"], []),
        ("Open backend/ai/retrieval/reranker.py", ["backend/ai/retrieval/reranker.py"], []),
        ("Open backend/app/models/code_chunk.py", ["backend/app/models/code_chunk.py"], []),
        ("Open backend/app/models/symbol_edge.py", ["backend/app/models/symbol_edge.py"], []),
        ("Open backend/app/core/redis.py", ["backend/app/core/redis.py"], []),
        ("Open backend/app/core/database.py", ["backend/app/core/database.py"], []),
        ("Open backend/ai/retrieval/code_tokenizer.py", ["backend/ai/retrieval/code_tokenizer.py"], []),
    ]),
    ("conceptual", "conceptual", [
        ("Explain how user authentication works", ["backend/app/core/auth.py", "backend/app/api/v1/auth.py"], []),
        ("Which file contains the login route?", ["backend/app/api/v1/auth.py"], []),
        ("How does hybrid retrieval aggregate results?", ["backend/ai/retrieval/hybrid.py", "backend/ai/retrieval/fusion.py"], []),
        ("How does incremental indexing detect changed files?", ["backend/indexer/incremental.py"], []),
        ("Describe the Redis result caching mechanism", ["backend/ai/retrieval/cache.py"], []),
        ("How does token rate limiting protect API endpoints?", ["backend/app/core/redis.py"], []),
        ("Explain how pgvector cosine similarity search works", ["backend/ai/retrieval/vector.py"], []),
        ("How does code-aware lexical search tokenize identifiers?", ["backend/ai/retrieval/code_tokenizer.py"], []),
        ("Explain reciprocal rank fusion smoothing with k=60", ["backend/ai/retrieval/fusion.py"], []),
        ("How does symbol graph traversal enforce repository isolation?", ["backend/ai/retrieval/graph_expansion.py"], []),
        ("Describe cross-encoder reranking latency trade-offs", ["backend/ai/retrieval/reranker.py"], []),
        ("How is the active index generation incremented?", ["backend/indexer/incremental.py"], []),
        ("Explain how the database session lifecycle is managed", ["backend/app/core/database.py"], []),
        ("What is the structure of code chunks in postgres?", ["backend/app/models/code_chunk.py"], []),
        ("How are symbol edges stored and categorized?", ["backend/app/models/symbol_edge.py"], []),
    ]),
    ("debugging", "debugging", [
        ("Why does token refresh fail?", ["backend/app/core/security.py"], []),
        ("What happens when repository lookup fails?", ["backend/app/api/v1/repositories.py"], []),
        ("Why is vector search raising syntax error on hnsw scan?", ["backend/ai/retrieval/vector.py"], []),
        ("Why does Redis connection timeout during peak traffic?", ["backend/app/core/redis.py"], []),
        ("Fix bug in code chunk line range calculation", ["backend/indexer/incremental.py"], []),
        ("Why is lexical search returning zero results for camelCase?", ["backend/ai/retrieval/code_tokenizer.py"], []),
        ("Error in JSON deserialization of cached retrieval payload", ["backend/ai/retrieval/cache_serialization.py"], []),
        ("Why does database session rollback fail during sync error?", ["backend/indexer/incremental.py"], []),
        ("Fix crash when symbol_id is null in graph expansion", ["backend/ai/retrieval/graph_expansion.py"], []),
        ("Why is cross-encoder predict throwing OOM on large batch?", ["backend/ai/retrieval/reranker.py"], []),
        ("Fix race condition on simultaneous cache misses", ["backend/ai/retrieval/cache.py"], []),
        ("Why did repository sync fail with duplicate key constraint?", ["backend/indexer/incremental.py"], []),
        ("Fix issue where stale index generation returns old code", ["backend/ai/retrieval/cache_keys.py"], []),
        ("Why is HNSW ef_search not applied in SQLite in-memory test?", ["backend/ai/retrieval/vector.py"], []),
        ("Error when weights length does not match result lists", ["backend/ai/retrieval/fusion.py"], []),
    ]),
    ("impact_analysis", "impact_analysis", [
        ("What functions call validate_user?", ["src/auth/service.py", "src/auth/login.py"], ["validate_user"]),
        ("Find all callers of create_session", ["src/auth/session.py", "src/auth/service.py"], ["create_session"]),
        ("Which components depend on VectorRetriever?", ["backend/ai/retrieval/hybrid.py"], ["VectorRetriever"]),
        ("What depends on CodeChunk schema changes?", ["backend/ai/retrieval/base.py", "backend/app/models/code_chunk.py"], ["CodeChunk"]),
        ("What calls build_retrieval_cache_key?", ["backend/ai/retrieval/hybrid.py"], ["build_retrieval_cache_key"]),
        ("Which functions invoke generate_code_search_text?", ["backend/indexer/incremental.py"], ["generate_code_search_text"]),
        ("What code is affected if symbol_edges table changes?", ["backend/ai/retrieval/graph_expansion.py"], ["SymbolEdge"]),
        ("Find callers of detect_query_intent", ["backend/ai/retrieval/fusion.py", "backend/ai/retrieval/hybrid.py"], ["detect_query_intent"]),
        ("What calls invalidate_repository on sync completion?", ["backend/indexer/incremental.py"], ["invalidate_repository"]),
        ("Which methods call resolve_hnsw_profile?", ["backend/ai/retrieval/hybrid.py"], ["resolve_hnsw_profile"]),
        ("Find all references to CrossEncoderReranker", ["backend/ai/retrieval/hybrid.py"], ["CrossEncoderReranker"]),
        ("What calls fuse_adaptive?", ["backend/ai/retrieval/hybrid.py"], ["fuse_adaptive"]),
        ("Which endpoints depend on get_async_redis_client?", ["backend/ai/retrieval/cache.py"], ["get_async_redis_client"]),
        ("What services use SymbolEdgeRepository?", ["backend/app/services/bug_graph_context_service.py"], ["SymbolEdgeRepository"]),
        ("Find all callers of get_settings in retrieval pipeline", ["backend/ai/retrieval/vector.py", "backend/ai/retrieval/cache.py"], ["get_settings"]),
    ]),
    ("test_generation", "test_generation", [
        ("Generate tests for payment service", ["src/services/payment.py"], []),
        ("Generate tests for code tokenizer", ["backend/ai/retrieval/code_tokenizer.py"], []),
        ("Create unit tests for adaptive HNSW", ["backend/ai/retrieval/vector.py"], []),
        ("Write test cases for retrieval cache serialization", ["backend/ai/retrieval/cache_serialization.py"], []),
        ("Generate tests for query intent classification", ["backend/ai/retrieval/fusion.py"], []),
        ("Create tests for symbol graph expansion bounds", ["backend/ai/retrieval/graph_expansion.py"], []),
        ("Write tests for repository-scoped cache invalidation", ["backend/ai/retrieval/cache.py"], []),
        ("Generate tests for incremental indexer transaction rollback", ["backend/indexer/incremental.py"], []),
        ("Create test suite for hybrid retriever graceful degradation", ["backend/ai/retrieval/hybrid.py"], []),
        ("Generate unit tests for cross-encoder reranker batching", ["backend/ai/retrieval/reranker.py"], []),
        ("Write tests for SQLite fallback on set local ef_search", ["backend/ai/retrieval/vector.py"], []),
        ("Create tests for stampede lock acquisition and release", ["backend/ai/retrieval/cache.py"], []),
        ("Generate tests for multi-source RRF weight validation", ["backend/ai/retrieval/fusion.py"], []),
        ("Write tests for GIN index code search tsquery", ["backend/ai/retrieval/lexical.py"], []),
        ("Generate tests for active index generation increment", ["backend/indexer/incremental.py"], []),
    ]),
    ("cross_file", "conceptual", [
        ("How does the API call reach the database?", ["backend/app/api/v1/repositories.py", "backend/app/repositories/base.py"], []),
        ("Trace authentication token from header to user model", ["backend/app/api/v1/auth.py", "src/auth/service.py"], []),
        ("How does an index sync job write chunks and embeddings?", ["backend/indexer/incremental.py", "backend/ai/retrieval/vector.py"], []),
        ("Follow search query from hybrid retriever to postgres", ["backend/ai/retrieval/hybrid.py", "backend/ai/retrieval/lexical.py"], []),
        ("How is a task execution plan transitioned to verification?", ["backend/app/services/task_execution_orchestrator.py"], []),
        ("Trace repository file ingestion into code symbols and chunks", ["backend/scanner/symbols.py", "backend/indexer/incremental.py"], []),
        ("How does code review orchestrator interact with LLM gateway?", ["backend/app/services/code_review_orchestrator.py"], []),
        ("Trace Redis cache set to serialization and network socket", ["backend/ai/retrieval/cache.py", "backend/ai/retrieval/cache_serialization.py"], []),
        ("How does bug detection pipeline assemble graph context?", ["backend/app/services/bug_graph_context_service.py"], []),
        ("Trace grounding validator check on retrieved code chunks", ["backend/ai/pipeline.py"], []),
        ("Follow user signup request through bcrypt hashing and DB commit", ["src/auth/service.py", "src/auth/crypto.py"], []),
        ("How does git branch creation isolate task workspaces?", ["backend/app/services/git_branch.py"], []),
        ("Trace task recovery orchestration upon worker crash", ["backend/app/services/task_recovery.py"], []),
        ("How does independent verifier run test commands in harness?", ["backend/app/services/independent_verifier.py"], []),
        ("Trace symbol edge extraction to database persistence", ["backend/scanner/graph.py", "backend/indexer/incremental.py"], []),
    ]),
    ("error_handling", "debugging", [
        ("Where is RetrievalUnavailableError handled?", ["backend/ai/retrieval/hybrid.py"], ["RetrievalUnavailableError"]),
        ("How are database rollback exceptions handled in sync worker?", ["backend/app/workers/sync_worker.py"], []),
        ("Where is token expiration exception caught in auth middleware?", ["src/middleware/jwt.py"], []),
        ("How does the system handle missing pgvector extension gracefully?", ["backend/ai/retrieval/vector.py"], []),
        ("Where are GitHub API 429 rate limit errors retried?", ["backend/app/services/git_branch.py"], []),
        ("How does cache deserialization handle corrupt JSON payloads?", ["backend/ai/retrieval/cache_serialization.py"], []),
        ("Where is Redis connection error caught during cache get?", ["backend/ai/retrieval/cache.py"], []),
        ("How does symbol graph expander handle missing tables or edges?", ["backend/ai/retrieval/graph_expansion.py"], []),
        ("Where is lexical search query syntax error caught?", ["backend/ai/retrieval/lexical.py"], []),
        ("How are subprocess timeout errors caught in verification?", ["backend/app/services/independent_verifier.py"], []),
        ("Where is invalid RRF k constant rejected with ValueError?", ["backend/ai/retrieval/fusion.py"], []),
        ("How does the application recover from database connection drops?", ["backend/app/core/database.py"], []),
        ("Where is file not found error handled in code viewer?", ["backend/app/api/v1/repositories.py"], []),
        ("How does incremental indexer handle git diff failure?", ["backend/indexer/incremental.py"], []),
        ("Where is embedding service timeout logged and bypassed?", ["backend/ai/retrieval/vector.py"], []),
    ]),
    ("configuration", "configuration_lookup", [
        ("Where is the database URL configured?", ["backend/app/core/config.py"], []),
        ("Where is the Redis connection string configured?", ["backend/app/core/config.py"], []),
        ("Where is RETRIEVAL_CACHE_ENABLED defined?", ["backend/app/core/config.py"], []),
        ("Where is HNSW ef_search default configured?", ["backend/app/core/config.py"], []),
        ("Where is active_chat_model configured?", ["backend/app/core/config.py"], []),
        ("Where is RETRIEVAL_CACHE_TTL_SECONDS set?", ["backend/app/core/config.py"], []),
        ("Where is CORS allowed origins list configured?", ["backend/app/core/config.py"], []),
        ("Where is JWT secret key and algorithm loaded?", ["backend/app/core/config.py"], []),
        ("Where is pgvector dimensions set to 768?", ["backend/app/models/code_chunk.py"], []),
        ("Where is Alembic target_metadata configured?", ["backend/migrations/env.py"], []),
        ("Where is the default candidate top_k defined?", ["backend/ai/retrieval/hybrid.py"], []),
        ("Where is default RRF k=60 constant defined?", ["backend/ai/retrieval/fusion.py"], []),
        ("Where is maximum cache payload bytes configured?", ["backend/app/core/config.py"], []),
        ("Where is GitHub OAuth client ID loaded?", ["backend/app/core/config.py"], []),
        ("Where is cross-encoder model name specified?", ["backend/ai/retrieval/reranker.py"], []),
    ]),
    ("security", "conceptual", [
        ("Where are user permissions and roles checked?", ["backend/app/core/auth.py"], []),
        ("Where is secret redaction performed on logs and chunks?", ["backend/app/core/security.py"], []),
        ("How is repository isolation enforced in lexical search?", ["backend/ai/retrieval/lexical.py"], []),
        ("How is tenant isolation maintained in symbol graph expansion?", ["backend/ai/retrieval/graph_expansion.py"], []),
        ("Where is git history scanned for private keys and tokens?", ["backend/app/services/git_branch.py"], []),
        ("How does CSRF protection validate request origins?", ["backend/app/core/auth.py"], []),
        ("Where is input path traversal prevented for repository files?", ["backend/app/core/security.py"], []),
        ("How are passwords hashed and salted with bcrypt?", ["src/auth/crypto.py"], []),
        ("Where is JWT token signature verified?", ["src/middleware/jwt.py"], []),
        ("How does rate limiting mitigate brute-force authentication attacks?", ["backend/app/core/redis.py"], []),
        ("Where is SQL injection prevented in pgvector raw queries?", ["backend/ai/retrieval/vector.py"], []),
        ("How are subprocess arguments sanitized against command injection?", ["backend/app/services/git_branch.py"], []),
        ("Where is workspace symlink traversal checked and reaped?", ["backend/app/services/git_branch.py"], []),
        ("How does GitHub installation upsert prevent cross-tenant hijacking?", ["backend/app/api/v1/github.py"], []),
        ("Where are security headers set on API responses?", ["backend/app/core/security.py"], []),
    ]),
]


def _build_dataset() -> list[BenchmarkQuery]:
    dataset: list[BenchmarkQuery] = []
    idx = 1
    for cat_name, intent, queries in _CATEGORIES:
        for q_text, files, symbols in queries:
            qid = f"Q{idx:03d}"
            grades: dict[str, int] = {}
            for rank_idx, f in enumerate(files):
                grades[f] = 3 if rank_idx == 0 else 2

            dataset.append(
                BenchmarkQuery(
                    id=qid,
                    query=q_text,
                    intent=intent,
                    category=cat_name,
                    expected_files=files,
                    expected_symbols=symbols,
                    relevance_grades=grades,
                    notes=f"Category: {cat_name}, Intent: {intent}",
                )
            )
            idx += 1
    return dataset


RETRIEVAL_BENCHMARK_DATASET = _build_dataset()


async def evaluate_retriever(
    retriever: Retriever,
    queries: list[BenchmarkQuery],
    repository_id: UUID | str,
) -> EvaluationReport:
    """
    Run the full evaluation benchmark across all dataset queries.
    """
    recalls_5: list[float] = []
    recalls_10: list[float] = []
    recalls_20: list[float] = []
    recalls_30: list[float] = []
    mrrs: list[float] = []
    ndcgs_5: list[float] = []
    ndcgs_8: list[float] = []
    ndcgs_10: list[float] = []
    precisions_1: list[float] = []
    precisions_5: list[float] = []
    latencies_ms: list[float] = []

    per_intent: dict[str, list[tuple[float, float, float]]] = {}

    for bq in queries:
        t0 = time.perf_counter()
        results: list[CodeChunk] = await retriever.retrieve(
            query=bq.query,
            repository_id=repository_id,
            top_k=30,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(elapsed_ms)

        # Deduplicate retrieved files preserving rank order
        retrieved_files: list[str] = []
        for c in results:
            if c.file_path and c.file_path not in retrieved_files:
                retrieved_files.append(c.file_path)
        relevant_files = set(bq.expected_files)

        r5 = compute_recall_at_k(retrieved_files, relevant_files, 5)
        r10 = compute_recall_at_k(retrieved_files, relevant_files, 10)
        r20 = compute_recall_at_k(retrieved_files, relevant_files, 20)
        r30 = compute_recall_at_k(retrieved_files, relevant_files, 30)

        mrr_val = compute_mrr(retrieved_files, relevant_files)

        ndcg_5 = compute_ndcg_at_k(retrieved_files, bq.relevance_grades, 5)
        ndcg_8 = compute_ndcg_at_k(retrieved_files, bq.relevance_grades, 8)
        ndcg_10 = compute_ndcg_at_k(retrieved_files, bq.relevance_grades, 10)

        p1 = compute_precision_at_k(retrieved_files, relevant_files, 1)
        p5 = compute_precision_at_k(retrieved_files, relevant_files, 5)

        recalls_5.append(r5)
        recalls_10.append(r10)
        recalls_20.append(r20)
        recalls_30.append(r30)
        mrrs.append(mrr_val)
        ndcgs_5.append(ndcg_5)
        ndcgs_8.append(ndcg_8)
        ndcgs_10.append(ndcg_10)
        precisions_1.append(p1)
        precisions_5.append(p5)

        if bq.intent not in per_intent:
            per_intent[bq.intent] = []
        per_intent[bq.intent].append((r10, mrr_val, ndcg_8))

    pcts = compute_latency_percentiles(latencies_ms)
    n = len(queries)

    intent_summary: dict[str, dict[str, float]] = {}
    for intent_name, triples in per_intent.items():
        intent_summary[intent_name] = {
            "recall_at_10": round(sum(t[0] for t in triples) / len(triples), 4),
            "mrr": round(sum(t[1] for t in triples) / len(triples), 4),
            "ndcg_at_8": round(sum(t[2] for t in triples) / len(triples), 4),
            "query_count": len(triples),
        }

    return EvaluationReport(
        total_queries=n,
        recall_at_5=round(sum(recalls_5) / n, 4),
        recall_at_10=round(sum(recalls_10) / n, 4),
        recall_at_20=round(sum(recalls_20) / n, 4),
        recall_at_30=round(sum(recalls_30) / n, 4),
        mrr=round(sum(mrrs) / n, 4),
        ndcg_at_5=round(sum(ndcgs_5) / n, 4),
        ndcg_at_8=round(sum(ndcgs_8) / n, 4),
        ndcg_at_10=round(sum(ndcgs_10) / n, 4),
        precision_at_1=round(sum(precisions_1) / n, 4),
        precision_at_5=round(sum(precisions_5) / n, 4),
        p50_latency_ms=pcts["p50"],
        p95_latency_ms=pcts["p95"],
        p99_latency_ms=pcts["p99"],
        per_intent_metrics=intent_summary,
    )


# ---------------------------------------------------------------------------
# Evidence-Level RAG Evaluation (Opt-in Extension)
# ---------------------------------------------------------------------------

VALID_EVIDENCE_OUTCOMES = frozenset({"answerable", "insufficient_source", "index_unavailable"})
VALID_EVIDENCE_SPLITS = frozenset({"tuning", "holdout"})


@dataclass(frozen=True)
class EvidenceTarget:
    """A pinned repository source requirement with line-span and SHA-256 identity."""

    target_id: str
    file_path: str
    start_line: int
    end_line: int
    source_sha256: str
    symbol_name: str | None = None
    declaration_start_line: int | None = None
    declaration_end_line: int | None = None
    declaration_sha256: str | None = None
    description: str = ""


@dataclass(frozen=True)
class EvidenceRequirementGroup:
    """One required group containing >=1 acceptable substitute EvidenceTarget options."""

    group_id: str
    targets: list[EvidenceTarget]
    description: str = ""


@dataclass(frozen=True)
class EvidenceClaim:
    """Human-reviewed claim linked to supporting requirement group IDs."""

    claim_id: str
    text: str
    supporting_requirement_ids: list[str] = field(default_factory=list)


@dataclass
class EvidenceCase:
    """Scenario definition wrapping legacy BenchmarkQuery plus evidence-level gold truth."""

    case_id: str
    question: str
    primary_category: str
    tags: list[str]
    split: str
    group_id: str
    commit_sha: str
    expected_outcome: str
    benchmark_query: BenchmarkQuery
    required_groups: list[EvidenceRequirementGroup] = field(default_factory=list)
    expected_status: str = "completed"
    allowed_claims: list[EvidenceClaim] = field(default_factory=list)
    prohibited_claims: list[str] = field(default_factory=list)
    controlled_inputs: dict[str, Any] = field(default_factory=dict)
    reviewer_notes: str = ""


@dataclass
class CaseEvidenceResult:
    """Detailed per-case evaluation output and provenance diagnostics."""

    case_id: str
    primary_category: str
    split: str
    expected_outcome: str
    actual_outcome: str
    actual_status: str
    index_generation: str | None = None
    source_revision: str | None = None
    cache_hit: bool | None = None
    file_recall_at_5: float | None = None
    file_mrr: float | None = None
    symbol_declaration_recall: float | None = None
    pre_fit_group_recall: float | None = None
    final_context_group_recall: float | None = None
    pre_fit_combined_agentic_recall: float | None = None
    line_coverage: float | None = None
    evidence_retention_ratio: float | None = None
    required_groups_total: int = 0
    required_groups_recovered_pre_fit: int = 0
    required_groups_recovered_final: int = 0
    missing_requirement_ids_pre_fit: list[str] = field(default_factory=list)
    missing_requirement_ids_final: list[str] = field(default_factory=list)
    raw_candidate_spans: list[dict[str, Any]] = field(default_factory=list)
    final_retained_spans: list[dict[str, Any]] = field(default_factory=list)
    invalid_evidence_diagnostics: list[dict[str, Any]] = field(default_factory=list)
    citation_overlap_valid_rate: float | None = None
    citation_strict_containment_rate: float | None = None
    citation_gold_target_match_rate: float | None = None
    abstention_correct: bool | None = None
    false_abstention: bool = False
    prohibited_claim_violated: bool = False
    unsupported_claim_rate: float | None = None
    retrieval_latency_ms: float = 0.0
    prep_latency_ms: float = 0.0
    grounding_latency_ms: float = 0.0
    end_to_end_latency_ms: float = 0.0
    estimated_input_tokens: int | None = None
    actual_input_tokens: int | None = None
    actual_output_tokens: int | None = None
    logical_model_calls: int = 0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass
class EvidenceEvaluationReport:
    """Aggregated evidence-level evaluation report with manifest, denominators, and legacy file_* metrics."""

    dataset_name: str
    split: str
    total_cases: int
    gold_commit_sha: str
    evaluator_code_sha: str | None
    index_generation: str | None
    tokenizer_mode: str
    cache_config: dict[str, Any]
    source_backend: str
    top_k: int
    # Legacy file_* metrics derived from the same captured retrieval
    file_recall_at_5: float
    file_recall_at_10: float
    file_recall_at_20: float
    file_recall_at_30: float
    file_mrr: float
    file_ndcg_at_5: float
    file_ndcg_at_8: float
    file_ndcg_at_10: float
    file_precision_at_1: float
    file_precision_at_5: float
    # Evidence-level metrics + denominators
    symbol_declaration_recall: float | None
    symbol_denominator: int
    required_group_recall_at_k: float | None
    pre_fit_group_recall: float | None
    final_context_group_recall: float | None
    required_group_denominator: int
    pre_fit_combined_agentic_recall: float | None
    agentic_group_denominator: int
    line_coverage: float | None
    required_line_denominator: int
    evidence_retention_ratio: float | None
    evidence_retention_denominator: int
    # Citation validity breakdown
    citation_overlap_validity_rate: float | None
    citation_strict_containment_rate: float | None
    citation_gold_target_match_rate: float | None
    citation_denominator: int
    # Abstention & readiness
    abstention_accuracy: float | None
    abstention_denominator: int
    false_abstention_rate: float | None
    answerable_denominator: int
    stale_index_rejection_rate: float | None
    stale_index_denominator: int
    # Answer support
    unsupported_claim_rate: float | None
    reviewed_sample_count: int
    prohibited_claim_violation_rate: float | None
    # Resource & latency telemetry
    retrieval_p50_ms: float
    retrieval_p95_ms: float
    prep_p50_ms: float
    prep_p95_ms: float
    grounding_p50_ms: float
    grounding_p95_ms: float
    e2e_p50_ms: float
    e2e_p95_ms: float
    total_estimated_input_tokens: int
    total_actual_input_tokens: int
    total_actual_output_tokens: int
    total_logical_model_calls: int
    per_category_metrics: dict[str, dict[str, Any]] = field(default_factory=dict)
    case_results: list[CaseEvidenceResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def normalize_lf_sha256(text: str) -> str:
    """Compute canonical LF-normalized SHA-256 hex digest."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def normalize_evidence_path(raw_path: str) -> str:
    """Normalize a repository-relative POSIX path, rejecting unsafe traversals or absolute paths."""
    if not isinstance(raw_path, str):
        raise ValueError(f"Evidence path must be a string, got {type(raw_path).__name__}")
    trimmed = raw_path.strip().replace("\\", "/")
    while trimmed.startswith("./"):
        trimmed = trimmed[2:]
    if not trimmed:
        raise ValueError("Evidence path must not be empty.")
    if trimmed.startswith("/") or (len(trimmed) >= 2 and trimmed[1] == ":"):
        raise ValueError(f"Evidence path must be repository-relative, got '{raw_path}'")
    posix = PurePosixPath(trimmed)
    if posix.is_absolute() or ".." in posix.parts:
        raise ValueError(f"Evidence path contains unsafe traversal: '{raw_path}'")
    normalized = "/".join(part for part in posix.parts if part and part != ".")
    if not normalized:
        raise ValueError(f"Invalid normalized path for '{raw_path}'")
    return normalized


class PinnedSourceLoader:
    """Load canonical source files strictly from a pinned git commit or explicit snapshot mapping."""

    def __init__(
        self,
        repo_root: Path | str | None = None,
        *,
        file_overrides: Mapping[str, str] | None = None,
    ) -> None:
        self._repo_root = Path(repo_root) if repo_root is not None else self._discover_repo_root()
        self._overrides: dict[str, str] | None = (
            {normalize_evidence_path(k): v.replace("\r\n", "\n").replace("\r", "\n") for k, v in file_overrides.items()}
            if file_overrides is not None
            else None
        )
        self._cache: dict[tuple[str, str], list[str]] = {}

    @staticmethod
    def _discover_repo_root() -> Path:
        here = Path(__file__).resolve()
        for parent in here.parents:
            if (parent / ".git").exists():
                return parent
        return here.parents[3]

    def get_lines(self, commit_sha: str, raw_path: str) -> list[str]:
        """Return 1-indexed source lines partitioned cleanly with LF endings for ``commit_sha``."""
        norm_path = normalize_evidence_path(raw_path)
        key = (commit_sha, norm_path)
        if key in self._cache:
            return self._cache[key]

        if self._overrides is not None:
            if norm_path not in self._overrides:
                raise FileNotFoundError(
                    f"Pinned source '{norm_path}' not present in snapshot mapping for commit '{commit_sha}'."
                )
            lines = self._overrides[norm_path].split("\n")
            self._cache[key] = lines
            return lines

        if not commit_sha or not commit_sha.strip():
            raise ValueError(f"Commit SHA is required to load pinned source '{norm_path}'.")

        proc = subprocess.run(
            ["git", "-C", str(self._repo_root), "show", f"{commit_sha}:{norm_path}"],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            stderr_txt = proc.stderr.decode("utf-8", errors="replace").strip()
            raise FileNotFoundError(
                f"Unable to load pinned source '{norm_path}' at commit '{commit_sha}': {stderr_txt}"
            )
        text = proc.stdout.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        lines = text.split("\n")
        self._cache[key] = lines
        return lines

    def get_span_text(self, commit_sha: str, raw_path: str, start_line: int, end_line: int) -> str:
        """Return exact inclusive 1-based line slice ``[start_line..end_line]``."""
        if start_line < 1 or end_line < start_line:
            raise ValueError(f"Invalid line span [{start_line}, {end_line}] for '{raw_path}'.")
        lines = self.get_lines(commit_sha, raw_path)
        if end_line > len(lines):
            raise ValueError(
                f"Span [{start_line}..{end_line}] exceeds pinned file length ({len(lines)} lines) for '{raw_path}'."
            )
        return "\n".join(lines[start_line - 1 : end_line])


def _redact_text(text: str) -> str:
    from app.core.secret_redaction import redact

    return redact(text)


def load_evidence_cases(dataset_path: Path | str | None = None) -> tuple[list[EvidenceCase], dict[str, Any]]:
    """Load structured EvidenceCase definitions from JSON fixture file."""
    path = (
        Path(dataset_path)
        if dataset_path is not None
        else Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "rag_evidence_cases.json"
    )
    payload = json.loads(path.read_text(encoding="utf-8"))
    raw_cases = payload.get("cases") if isinstance(payload, dict) else None
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError(f"Evidence dataset '{path}' contains no cases.")

    dataset_commit_sha = str(payload.get("commit_sha") or "").strip()
    cases: list[EvidenceCase] = []
    for raw in raw_cases:
        case_id = str(raw["case_id"])
        commit_sha = str(raw.get("commit_sha") or dataset_commit_sha).strip()
        groups: list[EvidenceRequirementGroup] = []
        expected_files_from_groups: list[str] = []
        for g_raw in raw.get("required_groups") or []:
            targets: list[EvidenceTarget] = []
            for t_raw in g_raw.get("targets") or []:
                norm_p = normalize_evidence_path(str(t_raw["file_path"]))
                if norm_p not in expected_files_from_groups:
                    expected_files_from_groups.append(norm_p)
                targets.append(
                    EvidenceTarget(
                        target_id=str(t_raw["target_id"]),
                        file_path=norm_p,
                        start_line=int(t_raw["start_line"]),
                        end_line=int(t_raw["end_line"]),
                        source_sha256=str(t_raw["source_sha256"]),
                        symbol_name=t_raw.get("symbol_name"),
                        declaration_start_line=(
                            int(t_raw["declaration_start_line"])
                            if t_raw.get("declaration_start_line") is not None
                            else None
                        ),
                        declaration_end_line=(
                            int(t_raw["declaration_end_line"])
                            if t_raw.get("declaration_end_line") is not None
                            else None
                        ),
                        declaration_sha256=t_raw.get("declaration_sha256"),
                        description=str(t_raw.get("description") or ""),
                    )
                )
            groups.append(
                EvidenceRequirementGroup(
                    group_id=str(g_raw["group_id"]),
                    targets=targets,
                    description=str(g_raw.get("description") or ""),
                )
            )

        exp_files = [normalize_evidence_path(p) for p in (raw.get("expected_files") or expected_files_from_groups)]
        rel_grades = {
            normalize_evidence_path(k): int(v)
            for k, v in (raw.get("relevance_grades") or {}).items()
        }
        if not rel_grades and exp_files:
            rel_grades = {fp: (3 if idx == 0 else 2) for idx, fp in enumerate(exp_files)}

        expected_symbols = [
            t.symbol_name
            for grp in groups
            for t in grp.targets
            if isinstance(t.symbol_name, str) and t.symbol_name.strip()
        ]
        bq = BenchmarkQuery(
            id=case_id,
            query=str(raw["question"]),
            intent=str(raw.get("intent") or "conceptual"),
            category=str(raw["primary_category"]),
            expected_files=exp_files,
            expected_symbols=expected_symbols,
            relevance_grades=rel_grades,
            notes=str(raw.get("reviewer_notes") or ""),
        )
        claims = [
            EvidenceClaim(
                claim_id=str(c["claim_id"]),
                text=str(c["text"]),
                supporting_requirement_ids=[str(r) for r in (c.get("supporting_requirement_ids") or [])],
            )
            for c in (raw.get("allowed_claims") or [])
        ]
        cases.append(
            EvidenceCase(
                case_id=case_id,
                question=str(raw["question"]),
                primary_category=str(raw["primary_category"]),
                tags=[str(t) for t in (raw.get("tags") or [])],
                split=str(raw["split"]),
                group_id=str(raw.get("group_id") or case_id),
                commit_sha=commit_sha,
                expected_outcome=str(raw["expected_outcome"]),
                benchmark_query=bq,
                required_groups=groups,
                expected_status=str(raw.get("expected_status") or "completed"),
                allowed_claims=claims,
                prohibited_claims=[str(p) for p in (raw.get("prohibited_claims") or [])],
                controlled_inputs=dict(raw.get("controlled_inputs") or {}),
                reviewer_notes=str(raw.get("reviewer_notes") or ""),
            )
        )

    meta = {
        "dataset_name": str(payload.get("dataset_name") or path.stem),
        "commit_sha": dataset_commit_sha,
        "schema_version": str(payload.get("schema_version") or "1.0"),
        "review_metadata": dict(payload.get("review_metadata") or {}),
    }
    return cases, meta


def validate_evidence_corpus(
    cases: Sequence[EvidenceCase],
    *,
    source_loader: PinnedSourceLoader,
) -> None:
    """Validate splits, paths, non-emptiness, and canonical SHA-256 hashes against pinned source."""
    if not cases:
        raise ValueError("Evidence evaluation dataset must not be empty.")

    seen_ids: set[str] = set()
    group_splits: dict[str, str] = {}

    for case in cases:
        if case.case_id in seen_ids:
            raise ValueError(f"Duplicate evidence case_id: '{case.case_id}'")
        seen_ids.add(case.case_id)

        if case.split not in VALID_EVIDENCE_SPLITS:
            raise ValueError(f"Invalid split '{case.split}' in case '{case.case_id}'.")
        prev_split = group_splits.get(case.group_id)
        if prev_split is not None and prev_split != case.split:
            raise ValueError(
                f"Split leakage detected for group_id '{case.group_id}': present in both '{prev_split}' and '{case.split}'."
            )
        group_splits[case.group_id] = case.split

        if case.expected_outcome not in VALID_EVIDENCE_OUTCOMES:
            raise ValueError(f"Invalid expected_outcome '{case.expected_outcome}' in case '{case.case_id}'.")
        if not case.commit_sha:
            raise ValueError(f"Case '{case.case_id}' is missing pinned commit_sha.")

        for grp in case.required_groups:
            if not grp.targets:
                raise ValueError(f"Requirement group '{grp.group_id}' in '{case.case_id}' has no targets.")
            for target in grp.targets:
                norm_p = normalize_evidence_path(target.file_path)
                span_txt = source_loader.get_span_text(case.commit_sha, norm_p, target.start_line, target.end_line)
                actual_sha = normalize_lf_sha256(span_txt)
                if actual_sha != target.source_sha256:
                    raise ValueError(
                        f"Gold source SHA mismatch for '{case.case_id}:{target.target_id}' "
                        f"({norm_p}:{target.start_line}-{target.end_line}): "
                        f"expected {target.source_sha256}, got {actual_sha}."
                    )
                if target.declaration_start_line is not None or target.declaration_end_line is not None:
                    if (
                        target.declaration_start_line is None
                        or target.declaration_end_line is None
                        or not target.declaration_sha256
                    ):
                        raise ValueError(
                            f"Target '{case.case_id}:{target.target_id}' must provide full declaration span and SHA."
                        )
                    decl_txt = source_loader.get_span_text(
                        case.commit_sha,
                        norm_p,
                        target.declaration_start_line,
                        target.declaration_end_line,
                    )
                    decl_sha = normalize_lf_sha256(decl_txt)
                    if decl_sha != target.declaration_sha256:
                        raise ValueError(
                            f"Gold declaration SHA mismatch for '{case.case_id}:{target.target_id}': "
                            f"expected {target.declaration_sha256}, got {decl_sha}."
                        )


def merge_line_intervals(intervals: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """Collapse overlapping or adjacent inclusive 1-based line intervals into a sorted union."""
    valid = [(s, e) for s, e in intervals if isinstance(s, int) and isinstance(e, int) and s >= 1 and e >= s]
    if not valid:
        return []
    valid.sort(key=lambda pair: (pair[0], pair[1]))
    merged: list[tuple[int, int]] = [valid[0]]
    for s, e in valid[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e + 1:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    return merged


def intervals_cover_span(merged_intervals: Sequence[tuple[int, int]], start_line: int, end_line: int) -> bool:
    """Return True iff merged interval union contiguously covers ``[start_line..end_line]``."""
    if start_line < 1 or end_line < start_line:
        return False
    return any(s <= start_line and e >= end_line for s, e in merged_intervals)


def covered_line_count(merged_intervals: Sequence[tuple[int, int]], start_line: int, end_line: int) -> int:
    """Return number of required lines in ``[start_line..end_line]`` covered by ``merged_intervals``."""
    if start_line < 1 or end_line < start_line:
        return 0
    total = 0
    for s, e in merged_intervals:
        lo = max(s, start_line)
        hi = min(e, end_line)
        if lo <= hi:
            total += hi - lo + 1
    return total


def verify_evidence_chunks_provenance(
    chunks: Sequence[Any],
    *,
    source_loader: PinnedSourceLoader,
    commit_sha: str,
) -> tuple[dict[str, list[tuple[int, int]]], list[dict[str, Any]]]:
    """Verify chunk spans against canonical redacted pinned source; return verified per-file unions + invalid diagnostics."""
    by_file: dict[str, list[tuple[int, int]]] = {}
    diagnostics: list[dict[str, Any]] = []

    for idx, ch in enumerate(chunks):
        raw_path = getattr(ch, "file_path", None)
        start_line = getattr(ch, "start_line", None)
        end_line = getattr(ch, "end_line", None)
        content = getattr(ch, "content", None)

        try:
            norm_path = normalize_evidence_path(str(raw_path or ""))
        except ValueError as path_exc:
            diagnostics.append({"chunk_index": idx, "file_path": raw_path, "reason": str(path_exc)})
            continue

        if (
            not isinstance(start_line, int)
            or isinstance(start_line, bool)
            or not isinstance(end_line, int)
            or isinstance(end_line, bool)
            or start_line < 1
            or end_line < start_line
        ):
            diagnostics.append({
                "chunk_index": idx,
                "file_path": norm_path,
                "start_line": start_line,
                "end_line": end_line,
                "reason": "invalid_line_bounds",
            })
            continue

        supplied_norm = str(content or "").replace("\r\n", "\n").replace("\r", "\n")
        supplied_lines = supplied_norm.split("\n")
        # Tolerate one optional trailing newline on chunk content when checking line parity
        if supplied_lines and supplied_lines[-1] == "" and len(supplied_lines) == (end_line - start_line + 2):
            supplied_lines = supplied_lines[:-1]
            supplied_norm = "\n".join(supplied_lines)

        try:
            pinned_raw = source_loader.get_span_text(commit_sha, norm_path, start_line, end_line)
        except Exception as src_exc:
            diagnostics.append({
                "chunk_index": idx,
                "file_path": norm_path,
                "start_line": start_line,
                "end_line": end_line,
                "reason": f"pinned_source_error:{src_exc}",
            })
            continue

        canonical_redacted = _redact_text(pinned_raw).replace("\r\n", "\n").replace("\r", "\n")
        expected_line_count = end_line - start_line + 1
        if len(supplied_lines) != expected_line_count or normalize_lf_sha256(supplied_norm) != normalize_lf_sha256(canonical_redacted):
            diagnostics.append({
                "chunk_index": idx,
                "file_path": norm_path,
                "start_line": start_line,
                "end_line": end_line,
                "supplied_line_count": len(supplied_lines),
                "expected_line_count": expected_line_count,
                "reason": "content_or_truncation_mismatch",
            })
            continue

        by_file.setdefault(norm_path, []).append((start_line, end_line))

    merged_by_file = {fp: merge_line_intervals(ivs) for fp, ivs in by_file.items()}
    return merged_by_file, diagnostics


def score_evidence_groups(
    case: EvidenceCase,
    verified_intervals_by_file: Mapping[str, Sequence[tuple[int, int]]],
) -> dict[str, Any]:
    """Score symbol recovery, strict group coverage, and line coverage against verified line unions."""
    if not case.required_groups:
        return {
            "recovered_group_ids": [],
            "missing_group_ids": [],
            "group_recall": None,
            "symbol_recovered_count": 0,
            "symbol_total": 0,
            "symbol_recall": None,
            "covered_lines": 0,
            "required_lines": 0,
            "line_coverage": None,
        }

    recovered_groups: list[str] = []
    missing_groups: list[str] = []
    symbol_total = 0
    symbol_recovered = 0
    total_req_lines = 0
    total_cov_lines = 0

    for grp in case.required_groups:
        grp_covered = False
        best_cov = 0
        # Use primary target's line count for line-coverage accounting when multiple substitutes exist
        primary_req_lines = max(1, grp.targets[0].end_line - grp.targets[0].start_line + 1)

        has_decl_targets = [
            t for t in grp.targets if t.declaration_start_line is not None and t.declaration_end_line is not None
        ]
        if has_decl_targets:
            symbol_total += 1
            if any(
                intervals_cover_span(
                    verified_intervals_by_file.get(t.file_path, ()),
                    int(t.declaration_start_line),
                    int(t.declaration_end_line),
                )
                for t in has_decl_targets
            ):
                symbol_recovered += 1

        for target in grp.targets:
            file_ivs = verified_intervals_by_file.get(target.file_path, ())
            if intervals_cover_span(file_ivs, target.start_line, target.end_line):
                grp_covered = True
                best_cov = target.end_line - target.start_line + 1
                primary_req_lines = best_cov
                break
            cov = covered_line_count(file_ivs, target.start_line, target.end_line)
            if cov > best_cov:
                best_cov = cov
                primary_req_lines = max(1, target.end_line - target.start_line + 1)

        total_req_lines += primary_req_lines
        total_cov_lines += best_cov
        if grp_covered:
            recovered_groups.append(grp.group_id)
        else:
            missing_groups.append(grp.group_id)

    return {
        "recovered_group_ids": recovered_groups,
        "missing_group_ids": missing_groups,
        "group_recall": len(recovered_groups) / float(len(case.required_groups)),
        "symbol_recovered_count": symbol_recovered,
        "symbol_total": symbol_total,
        "symbol_recall": (symbol_recovered / float(symbol_total)) if symbol_total > 0 else None,
        "covered_lines": total_cov_lines,
        "required_lines": total_req_lines,
        "line_coverage": (total_cov_lines / float(total_req_lines)) if total_req_lines > 0 else None,
    }


def _score_answer_citations(
    answer: Any,
    final_intervals_by_file: Mapping[str, Sequence[tuple[int, int]]],
    case: EvidenceCase,
) -> tuple[int, int, int, int]:
    """Return (total_citations, overlap_valid_count, strict_contained_count, gold_target_matched_count)."""
    sources = list(getattr(answer, "sources", None) or [])
    if not sources:
        return 0, 0, 0, 0

    from ai.schemas.grounding import spans_overlap

    gold_by_file: dict[str, list[tuple[int, int]]] = {}
    for grp in case.required_groups:
        for t in grp.targets:
            gold_by_file.setdefault(t.file_path, []).append((t.start_line, t.end_line))

    overlap_ok = 0
    strict_ok = 0
    gold_ok = 0
    for src in sources:
        raw_fp = getattr(src, "file", "") or ""
        try:
            norm_fp = normalize_evidence_path(raw_fp)
        except ValueError:
            continue
        s_ln = getattr(src, "start_line", 0)
        e_ln = getattr(src, "end_line", 0)
        if not isinstance(s_ln, int) or not isinstance(e_ln, int) or s_ln < 1 or e_ln < s_ln:
            continue

        file_ivs = final_intervals_by_file.get(norm_fp, ())
        if any(spans_overlap(s_ln, e_ln, iv_s, iv_e) for iv_s, iv_e in file_ivs):
            overlap_ok += 1
        if intervals_cover_span(file_ivs, s_ln, e_ln):
            strict_ok += 1
        if any(spans_overlap(s_ln, e_ln, gs, ge) for gs, ge in gold_by_file.get(norm_fp, ())):
            gold_ok += 1

    return len(sources), overlap_ok, strict_ok, gold_ok


class _RecordingRetriever:
    """Request-local adapter capturing exact raw candidates returned in one retrieve call."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.last_raw_chunks: list[CodeChunk] = []
        self.call_count: int = 0
        self.last_metrics: dict[str, Any] = {}
        if hasattr(inner, "_state_reader"):
            self._state_reader = inner._state_reader

    async def retrieve(self, *args: Any, **kwargs: Any) -> list[CodeChunk]:
        self.call_count += 1
        res = await self._inner.retrieve(*args, **kwargs)
        captured = list(res or [])
        self.last_raw_chunks = captured
        inner_metrics = getattr(self._inner, "last_metrics", None)
        if isinstance(inner_metrics, dict):
            self.last_metrics = dict(inner_metrics)
        return captured


def _build_default_pipeline_for_case(
    *,
    retriever: Any,
    llm_gateway: Any,
    db_session: Any,
    state_reader: Any,
    controlled_inputs: Mapping[str, Any],
) -> Any:
    from unittest.mock import MagicMock

    from ai.pipeline import RAGPipeline
    from ai.schemas.grounding import GroundingValidator

    max_ctx = int(controlled_inputs.get("max_context_tokens", 12_000))
    max_out = int(controlled_inputs.get("reserved_output_tokens", controlled_inputs.get("max_output_tokens", 1_024)))
    validator = GroundingValidator(
        db_session=db_session if db_session is not None else MagicMock()
    )
    return RAGPipeline(
        retriever=retriever,
        llm_gateway=llm_gateway,
        grounding_validator=validator,
        max_context_tokens=max_ctx,
        max_output_tokens=max_out,
        db_session=db_session,
        state_reader=state_reader,
        require_ready_index=(state_reader is not None),
    )


async def evaluate_evidence_pipeline(
    cases: Sequence[EvidenceCase],
    *,
    retriever: Any,
    repository_id: UUID | str,
    source_loader: PinnedSourceLoader | None = None,
    pipeline_factory: Callable[[Any, EvidenceCase], Any] | None = None,
    llm_gateway: Any = None,
    db_session: Any = None,
    state_reader_factory: Callable[[EvidenceCase], Any] | None = None,
    top_k: int = 8,
    split: str = "all",
    dataset_name: str = "rag_evidence_cases",
    source_backend: str = "custom",
    cache_config: Mapping[str, Any] | None = None,
    evaluator_code_sha: str | None = None,
    index_generation: str | None = None,
) -> EvidenceEvaluationReport:
    """Run opt-in evidence-level evaluation capturing retrieval + real RAGPipeline context assembly."""
    selected_cases = [c for c in cases if split == "all" or c.split == split]
    if not selected_cases:
        raise ValueError(f"No evidence cases selected for split='{split}'.")

    loader = source_loader or PinnedSourceLoader()
    validate_evidence_corpus(selected_cases, source_loader=loader)

    from ai.context.token_budget import get_tokenizer_mode
    from ai.pipeline import _PreparedChat
    from app.core.errors import APIError

    repo_uuid = repository_id if isinstance(repository_id, UUID) else UUID(str(repository_id))
    tokenizer_mode = get_tokenizer_mode()
    eff_code_sha = evaluator_code_sha
    if eff_code_sha is None:
        try:
            proc = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                capture_output=True,
                check=False,
            )
            if proc.returncode == 0:
                eff_code_sha = proc.stdout.decode("utf-8").strip()
        except Exception:
            eff_code_sha = None

    case_results: list[CaseEvidenceResult] = []
    # Aggregate accumulators with explicit denominators
    recalls_5: list[float] = []
    recalls_10: list[float] = []
    recalls_20: list[float] = []
    recalls_30: list[float] = []
    mrrs: list[float] = []
    ndcgs_5: list[float] = []
    ndcgs_8: list[float] = []
    ndcgs_10: list[float] = []
    precisions_1: list[float] = []
    precisions_5: list[float] = []

    sym_rec_total = 0
    sym_den_total = 0
    grp_rec_pre_total = 0
    grp_rec_final_total = 0
    grp_den_total = 0
    agentic_rec_total = 0
    agentic_den_total = 0
    lines_cov_total = 0
    lines_req_total = 0
    ret_both_total = 0
    ret_prefit_den = 0

    cit_total_den = 0
    cit_overlap_ok = 0
    cit_strict_ok = 0
    cit_gold_ok = 0

    abst_den = 0
    abst_ok = 0
    ans_den = 0
    false_abst_count = 0
    stale_den = 0
    stale_rejected = 0
    prohibited_viol = 0
    reviewed_unsupported_sum = 0.0
    reviewed_count = 0

    ret_lats: list[float] = []
    prep_lats: list[float] = []
    grd_lats: list[float] = []
    e2e_lats: list[float] = []
    est_in_tokens_sum = 0
    act_in_tokens_sum = 0
    act_out_tokens_sum = 0
    model_calls_sum = 0

    for case in selected_cases:
        rec_retriever = _RecordingRetriever(retriever)
        case_state_reader = state_reader_factory(case) if state_reader_factory is not None else None
        if pipeline_factory is not None:
            pipeline = pipeline_factory(rec_retriever, case)
        else:
            pipeline = _build_default_pipeline_for_case(
                retriever=rec_retriever,
                llm_gateway=llm_gateway,
                db_session=db_session,
                state_reader=case_state_reader,
                controlled_inputs=case.controlled_inputs,
            )

        t_case0 = time.perf_counter()
        raw_chunks: list[CodeChunk] = []
        retained_chunks: list[CodeChunk] = []
        actual_status = "completed"
        actual_outcome = "answerable"
        case_gen = index_generation
        case_rev: str | None = None
        case_cache_hit: bool | None = None
        prep_latency_ms = 0.0
        retrieval_latency_ms = 0.0
        grounding_latency_ms = 0.0
        est_tokens: int | None = None
        act_in_toks: int | None = None
        act_out_toks: int | None = None
        logical_calls = 0
        raw_ans: Any = None
        answer_obj: Any = None
        err_msg: str | None = None

        try:
            history = list(case.controlled_inputs.get("history") or [])
            memory = list(case.controlled_inputs.get("memory") or [])
            prepared = await pipeline._prepare_chat(
                case.question,
                repo_uuid,
                history,
                memory,
                case.controlled_inputs.get("model"),
                None,
            )
            if isinstance(prepared, _PreparedChat):
                raw_chunks = list(prepared.raw_chunks or rec_retriever.last_raw_chunks)
                retrieval_latency_ms = float(prepared.retrieval_latency_ms)
                prep_latency_ms = float(prepared.context_build_ms + prepared.prompt_build_ms)
                est_tokens = (
                    int(prepared.prompt_estimate.estimated_tokens)
                    if prepared.prompt_estimate is not None
                    else None
                )
                if prepared.expected_index_state is not None:
                    case_gen = prepared.expected_index_state.active_index_generation
                    case_rev = prepared.expected_index_state.source_revision

                # Verify code evidence chunks genuinely survived into assembled prompt messages
                from ai.context.renderers import render_repository_data

                rendered_code_text = render_repository_data(prepared.ctx)
                retained_chunks = [
                    ch
                    for ch in prepared.ctx.code_chunks
                    if (getattr(ch, "content", "") or "").strip()
                    and (getattr(ch, "content", "") in rendered_code_text)
                ]

                if llm_gateway is not None:
                    llm_t0 = time.perf_counter()
                    raw_ans = await pipeline._generate_with_repair(
                        messages=prepared.messages,
                        original_question=prepared.question,
                        model=prepared.model,
                        request=prepared.request,
                    )
                    logical_calls += 1
                    grd_t0 = time.perf_counter()
                    answer_obj = await pipeline._ground_and_redact(raw_ans, prepared)
                    grounding_latency_ms = (time.perf_counter() - grd_t0) * 1000.0
                    actual_status = str(getattr(answer_obj, "status", "completed"))
                    if getattr(pipeline, "last_metrics", None):
                        act_in_toks = pipeline.last_metrics.get("actual_input_tokens")
                        act_out_toks = pipeline.last_metrics.get("actual_output_tokens")
                else:
                    actual_status = "prepared_only"
                actual_outcome = "insufficient_source" if actual_status in ("no_match", "retrieval_degraded") else "answerable"
            else:
                answer_obj = prepared
                raw_chunks = list(rec_retriever.last_raw_chunks)
                actual_status = str(getattr(prepared, "status", "no_match"))
                actual_outcome = "index_unavailable" if actual_status == "index_not_ready" else "insufficient_source"
        except (APIError, RepositoryIndexUnavailableError) as avail_exc:
            raw_chunks = list(rec_retriever.last_raw_chunks)
            actual_status = "index_unavailable"
            actual_outcome = "index_unavailable"
            err_msg = str(avail_exc)
        except Exception as run_exc:
            raw_chunks = list(rec_retriever.last_raw_chunks)
            actual_status = "error"
            actual_outcome = "error"
            err_msg = str(run_exc)

        e2e_ms = (time.perf_counter() - t_case0) * 1000.0
        if rec_retriever.last_metrics:
            if "cache_hit" in rec_retriever.last_metrics:
                case_cache_hit = bool(rec_retriever.last_metrics["cache_hit"])
            if case_gen is None:
                case_gen = rec_retriever.last_metrics.get("meta", {}).get("index_generation") or rec_retriever.last_metrics.get("index_generation")

        # Legacy file_* metrics computed from exact same captured raw_chunks (in retrieval order)
        bq = case.benchmark_query
        if case.expected_outcome == "answerable" and bq.expected_files:
            ret_files_ordered: list[str] = []
            for c in raw_chunks:
                raw_fp = getattr(c, "file_path", "") or ""
                try:
                    nfp = normalize_evidence_path(raw_fp)
                except ValueError:
                    nfp = raw_fp
                if nfp and nfp not in ret_files_ordered:
                    ret_files_ordered.append(nfp)
            rel_set = set(bq.expected_files)
            r5 = compute_recall_at_k(ret_files_ordered, rel_set, 5)
            r10 = compute_recall_at_k(ret_files_ordered, rel_set, 10)
            r20 = compute_recall_at_k(ret_files_ordered, rel_set, 20)
            r30 = compute_recall_at_k(ret_files_ordered, rel_set, 30)
            mrr_v = compute_mrr(ret_files_ordered, rel_set)
            nd5 = compute_ndcg_at_k(ret_files_ordered, bq.relevance_grades, 5)
            nd8 = compute_ndcg_at_k(ret_files_ordered, bq.relevance_grades, 8)
            nd10 = compute_ndcg_at_k(ret_files_ordered, bq.relevance_grades, 10)
            p1 = compute_precision_at_k(ret_files_ordered, rel_set, 1)
            p5 = compute_precision_at_k(ret_files_ordered, rel_set, 5)
            recalls_5.append(r5)
            recalls_10.append(r10)
            recalls_20.append(r20)
            recalls_30.append(r30)
            mrrs.append(mrr_v)
            ndcgs_5.append(nd5)
            ndcgs_8.append(nd8)
            ndcgs_10.append(nd10)
            precisions_1.append(p1)
            precisions_5.append(p5)
        else:
            r5 = None
            mrr_v = None

        # Pre-fit & Final verified evidence scoring (skip scoring retrieval recall for index_unavailable scenarios)
        pre_fit_ivs, pre_diags = verify_evidence_chunks_provenance(
            raw_chunks[:top_k], source_loader=loader, commit_sha=case.commit_sha
        )
        final_ivs, final_diags = verify_evidence_chunks_provenance(
            retained_chunks, source_loader=loader, commit_sha=case.commit_sha
        )
        pre_score = score_evidence_groups(case, pre_fit_ivs)
        final_score = score_evidence_groups(case, final_ivs)

        retention_ratio: float | None = None
        if case.expected_outcome == "answerable" and case.required_groups:
            n_groups = len(case.required_groups)
            grp_den_total += n_groups
            grp_rec_pre_total += len(pre_score["recovered_group_ids"])
            grp_rec_final_total += len(final_score["recovered_group_ids"])
            sym_den_total += pre_score["symbol_total"]
            sym_rec_total += pre_score["symbol_recovered_count"]
            lines_cov_total += pre_score["covered_lines"]
            lines_req_total += pre_score["required_lines"]

            both_recovered = len(set(pre_score["recovered_group_ids"]) & set(final_score["recovered_group_ids"]))
            pre_den = len(pre_score["recovered_group_ids"])
            if pre_den > 0:
                ret_prefit_den += pre_den
                ret_both_total += both_recovered
                retention_ratio = both_recovered / float(pre_den)

        # Citation validity metrics
        c_overlap = None
        c_strict = None
        c_gold = None
        citation_subject = answer_obj if (answer_obj is not None and getattr(answer_obj, "sources", None)) else raw_ans if "raw_ans" in locals() and raw_ans is not None else answer_obj
        if citation_subject is not None:
            c_tot, c_ov, c_st, c_gd = _score_answer_citations(citation_subject, final_ivs, case)
            if c_tot > 0:
                cit_total_den += c_tot
                cit_overlap_ok += c_ov
                cit_strict_ok += c_st
                cit_gold_ok += c_gd
                c_overlap = c_ov / float(c_tot)
                c_strict = c_st / float(c_tot)
                c_gold = c_gd / float(c_tot)

        # Outcome, abstention, stale-index, prohibited claim checks
        abst_correct: bool | None = None
        false_abst = False
        if case.expected_outcome == "insufficient_source":
            abst_den += 1
            abst_correct = actual_status != "completed" and actual_outcome != "answerable" and not getattr(answer_obj, "sources", [])
            if abst_correct:
                abst_ok += 1
        elif case.expected_outcome == "index_unavailable":
            stale_den += 1
            abst_den += 1
            abst_correct = actual_outcome == "index_unavailable" and logical_calls == 0
            if abst_correct:
                stale_rejected += 1
                abst_ok += 1
        elif case.expected_outcome == "answerable":
            ans_den += 1
            if actual_outcome in ("insufficient_source", "index_unavailable") and answer_obj is not None:
                false_abst = True
                false_abst_count += 1

        prohib_hit = False
        if answer_obj is not None and case.prohibited_claims:
            ans_lower = str(getattr(answer_obj, "answer", "") or "").lower()
            prohib_hit = any(p.lower() in ans_lower for p in case.prohibited_claims)
            if prohib_hit:
                prohibited_viol += 1

        if actual_outcome != "index_unavailable":
            ret_lats.append(retrieval_latency_ms)
            prep_lats.append(prep_latency_ms)
            grd_lats.append(grounding_latency_ms)
            e2e_lats.append(e2e_ms)
        if est_tokens is not None:
            est_in_tokens_sum += est_tokens
        if act_in_toks is not None:
            act_in_tokens_sum += int(act_in_toks)
        if act_out_toks is not None:
            act_out_tokens_sum += int(act_out_toks)
        model_calls_sum += logical_calls

        case_results.append(
            CaseEvidenceResult(
                case_id=case.case_id,
                primary_category=case.primary_category,
                split=case.split,
                expected_outcome=case.expected_outcome,
                actual_outcome=actual_outcome,
                actual_status=actual_status,
                index_generation=case_gen,
                source_revision=case_rev,
                cache_hit=case_cache_hit,
                file_recall_at_5=round(r5, 4) if r5 is not None else None,
                file_mrr=round(mrr_v, 4) if mrr_v is not None else None,
                symbol_declaration_recall=pre_score["symbol_recall"],
                pre_fit_group_recall=pre_score["group_recall"],
                final_context_group_recall=final_score["group_recall"],
                line_coverage=pre_score["line_coverage"],
                evidence_retention_ratio=retention_ratio,
                required_groups_total=len(case.required_groups),
                required_groups_recovered_pre_fit=len(pre_score["recovered_group_ids"]),
                required_groups_recovered_final=len(final_score["recovered_group_ids"]),
                missing_requirement_ids_pre_fit=list(pre_score["missing_group_ids"]),
                missing_requirement_ids_final=list(final_score["missing_group_ids"]),
                raw_candidate_spans=[
                    {"file_path": getattr(c, "file_path", ""), "start_line": getattr(c, "start_line", 0), "end_line": getattr(c, "end_line", 0)}
                    for c in raw_chunks
                ],
                final_retained_spans=[
                    {"file_path": getattr(c, "file_path", ""), "start_line": getattr(c, "start_line", 0), "end_line": getattr(c, "end_line", 0)}
                    for c in retained_chunks
                ],
                invalid_evidence_diagnostics=pre_diags + final_diags,
                citation_overlap_valid_rate=c_overlap,
                citation_strict_containment_rate=c_strict,
                citation_gold_target_match_rate=c_gold,
                abstention_correct=abst_correct,
                false_abstention=false_abst,
                prohibited_claim_violated=prohib_hit,
                retrieval_latency_ms=round(retrieval_latency_ms, 3),
                prep_latency_ms=round(prep_latency_ms, 3),
                grounding_latency_ms=round(grounding_latency_ms, 3),
                end_to_end_latency_ms=round(e2e_ms, 3),
                estimated_input_tokens=est_tokens,
                actual_input_tokens=act_in_toks,
                actual_output_tokens=act_out_toks,
                logical_model_calls=logical_calls,
                error=err_msg,
            )
        )

    # Per-category summary with denominators
    per_cat: dict[str, dict[str, Any]] = {}
    for res in case_results:
        bucket = per_cat.setdefault(
            res.primary_category,
            {"case_count": 0, "group_den": 0, "pre_fit_cov": 0, "final_cov": 0, "false_abstentions": 0},
        )
        bucket["case_count"] += 1
        if res.expected_outcome == "answerable":
            bucket["group_den"] += res.required_groups_total
            bucket["pre_fit_cov"] += res.required_groups_recovered_pre_fit
            bucket["final_cov"] += res.required_groups_recovered_final
        if res.false_abstention:
            bucket["false_abstentions"] += 1
    for cat_vals in per_cat.values():
        g_den = cat_vals["group_den"]
        cat_vals["pre_fit_group_recall"] = round(cat_vals["pre_fit_cov"] / g_den, 4) if g_den > 0 else None
        cat_vals["final_context_group_recall"] = round(cat_vals["final_cov"] / g_den, 4) if g_den > 0 else None

    ret_pcts = compute_latency_percentiles(ret_lats)
    prep_pcts = compute_latency_percentiles(prep_lats)
    grd_pcts = compute_latency_percentiles(grd_lats)
    e2e_pcts = compute_latency_percentiles(e2e_lats)
    n_file = len(recalls_5) or 1

    return EvidenceEvaluationReport(
        dataset_name=dataset_name,
        split=split,
        total_cases=len(case_results),
        gold_commit_sha=selected_cases[0].commit_sha,
        evaluator_code_sha=eff_code_sha,
        index_generation=index_generation,
        tokenizer_mode=tokenizer_mode,
        cache_config=dict(cache_config or {}),
        source_backend=source_backend,
        top_k=top_k,
        file_recall_at_5=round(sum(recalls_5) / n_file, 4) if recalls_5 else 0.0,
        file_recall_at_10=round(sum(recalls_10) / n_file, 4) if recalls_10 else 0.0,
        file_recall_at_20=round(sum(recalls_20) / n_file, 4) if recalls_20 else 0.0,
        file_recall_at_30=round(sum(recalls_30) / n_file, 4) if recalls_30 else 0.0,
        file_mrr=round(sum(mrrs) / n_file, 4) if mrrs else 0.0,
        file_ndcg_at_5=round(sum(ndcgs_5) / n_file, 4) if ndcgs_5 else 0.0,
        file_ndcg_at_8=round(sum(ndcgs_8) / n_file, 4) if ndcgs_8 else 0.0,
        file_ndcg_at_10=round(sum(ndcgs_10) / n_file, 4) if ndcgs_10 else 0.0,
        file_precision_at_1=round(sum(precisions_1) / n_file, 4) if precisions_1 else 0.0,
        file_precision_at_5=round(sum(precisions_5) / n_file, 4) if precisions_5 else 0.0,
        symbol_declaration_recall=round(sym_rec_total / sym_den_total, 4) if sym_den_total > 0 else None,
        symbol_denominator=sym_den_total,
        required_group_recall_at_k=round(grp_rec_pre_total / grp_den_total, 4) if grp_den_total > 0 else None,
        pre_fit_group_recall=round(grp_rec_pre_total / grp_den_total, 4) if grp_den_total > 0 else None,
        final_context_group_recall=round(grp_rec_final_total / grp_den_total, 4) if grp_den_total > 0 else None,
        required_group_denominator=grp_den_total,
        pre_fit_combined_agentic_recall=round(agentic_rec_total / agentic_den_total, 4) if agentic_den_total > 0 else None,
        agentic_group_denominator=agentic_den_total,
        line_coverage=round(lines_cov_total / lines_req_total, 4) if lines_req_total > 0 else None,
        required_line_denominator=lines_req_total,
        evidence_retention_ratio=round(ret_both_total / ret_prefit_den, 4) if ret_prefit_den > 0 else None,
        evidence_retention_denominator=ret_prefit_den,
        citation_overlap_validity_rate=round(cit_overlap_ok / cit_total_den, 4) if cit_total_den > 0 else None,
        citation_strict_containment_rate=round(cit_strict_ok / cit_total_den, 4) if cit_total_den > 0 else None,
        citation_gold_target_match_rate=round(cit_gold_ok / cit_total_den, 4) if cit_total_den > 0 else None,
        citation_denominator=cit_total_den,
        abstention_accuracy=round(abst_ok / abst_den, 4) if abst_den > 0 else None,
        abstention_denominator=abst_den,
        false_abstention_rate=round(false_abst_count / ans_den, 4) if ans_den > 0 else None,
        answerable_denominator=ans_den,
        stale_index_rejection_rate=round(stale_rejected / stale_den, 4) if stale_den > 0 else None,
        stale_index_denominator=stale_den,
        unsupported_claim_rate=round(reviewed_unsupported_sum / reviewed_count, 4) if reviewed_count > 0 else None,
        reviewed_sample_count=reviewed_count,
        prohibited_claim_violation_rate=round(prohibited_viol / len(case_results), 4) if case_results else None,
        retrieval_p50_ms=ret_pcts["p50"],
        retrieval_p95_ms=ret_pcts["p95"],
        prep_p50_ms=prep_pcts["p50"],
        prep_p95_ms=prep_pcts["p95"],
        grounding_p50_ms=grd_pcts["p50"],
        grounding_p95_ms=grd_pcts["p95"],
        e2e_p50_ms=e2e_pcts["p50"],
        e2e_p95_ms=e2e_pcts["p95"],
        total_estimated_input_tokens=est_in_tokens_sum,
        total_actual_input_tokens=act_in_tokens_sum,
        total_actual_output_tokens=act_out_tokens_sum,
        total_logical_model_calls=model_calls_sum,
        per_category_metrics=per_cat,
        case_results=case_results,
    )
