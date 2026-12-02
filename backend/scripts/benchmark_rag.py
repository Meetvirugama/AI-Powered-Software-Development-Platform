"""Run the deterministic RAG retrieval fixture benchmark and opt-in evidence-level evaluation."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from ai.retrieval.base import CodeChunk, RepositoryIndexUnavailableError, Retriever
from ai.retrieval.evaluation import (
    EvidenceCase,
    PinnedSourceLoader,
    evaluate_evidence_pipeline,
    load_evidence_cases,
)
from ai.retrieval.index_state import RepositoryIndexState
from scripts.benchmark_quality_suite import (
    run_rag_retrieval_benchmark,
)


class _PinnedEvidenceFixtureRetriever(Retriever):
    """Deterministic fixture-surrogate retriever seeded strictly from pinned corpus slices."""

    def __init__(self, cases: list[EvidenceCase], loader: PinnedSourceLoader, *, repository_id: Any = None) -> None:
        self._chunks_by_query: dict[str, list[CodeChunk]] = {}
        repo_id = repository_id or uuid4()
        for case in cases:
            if case.expected_outcome != "answerable":
                self._chunks_by_query[case.question] = []
                continue
            case_chunks: list[CodeChunk] = []
            for idx, grp in enumerate(case.required_groups):
                target = grp.targets[0]
                text = loader.get_span_text(case.commit_sha, target.file_path, target.start_line, target.end_line)
                case_chunks.append(
                    CodeChunk(
                        id=uuid4(),
                        repository_id=repo_id,
                        file_id=uuid4(),
                        symbol_id=uuid4(),
                        content=text,
                        token_count=max(1, len(text.split())),
                        start_line=target.start_line,
                        end_line=target.end_line,
                        content_hash=target.source_sha256,
                        score=max(0.1, 0.99 - idx * 0.05),
                        file_path=target.file_path,
                        metadata={
                            "index_generation": "gen_fixture_ready",
                            "source_revision": case.commit_sha,
                        },
                    )
                )
            self._chunks_by_query[case.question] = case_chunks

    async def retrieve(
        self,
        query: str,
        repository_id: Any,
        top_k: int = 30,
        **kwargs: Any,
    ) -> list[CodeChunk]:
        return list(self._chunks_by_query.get(query, []))[:top_k]


async def run_evidence_fixtures_benchmark(
    *,
    dataset_path: str | None = None,
    split: str = "tuning",
    pinned_commit: str | None = None,
    cache_mode: str = "cold",
    profile: str | None = None,
    provider: str | None = None,
    reranker: str = "none",
    output_json: str | None = None,
) -> int:
    """Run opt-in evidence-level evaluation over reviewed pinned fixtures."""
    cases, meta = load_evidence_cases(dataset_path)
    if pinned_commit:
        for c in cases:
            if c.commit_sha != pinned_commit:
                raise ValueError(
                    f"Case '{c.case_id}' commit_sha '{c.commit_sha}' does not match --pinned-commit '{pinned_commit}'."
                )

    loader = PinnedSourceLoader()
    repo_id = uuid4()
    fixture_retriever = _PinnedEvidenceFixtureRetriever(cases, loader, repository_id=repo_id)

    def _state_reader_for_case(case: EvidenceCase) -> Any:
        calls = 0

        async def _reader(_rid: Any) -> RepositoryIndexState:
            nonlocal calls
            calls += 1
            if case.expected_status == "index_not_ready":
                return RepositoryIndexState(
                    repository_id=repo_id,
                    sync_status="SYNCING",
                    active_index_generation="syncing_fixture",
                )
            if case.expected_status == "index_changed":
                gen = "gen_fixture_1" if calls == 1 else "gen_fixture_2"
                return RepositoryIndexState(
                    repository_id=repo_id,
                    sync_status="SYNCED",
                    active_index_generation=gen,
                )
            return RepositoryIndexState(
                repository_id=repo_id,
                sync_status="SYNCED",
                active_index_generation="gen_fixture_ready",
                last_indexed_commit_sha=case.commit_sha,
            )

        return _reader

    report = await evaluate_evidence_pipeline(
        cases,
        retriever=fixture_retriever,
        repository_id=repo_id,
        source_loader=loader,
        state_reader_factory=_state_reader_for_case,
        split=split,
        dataset_name=str(meta.get("dataset_name") or "rag_evidence_cases"),
        source_backend="fixture_surrogate",
        cache_config={
            "cache_mode": cache_mode,
            "profile": profile,
            "provider": provider,
            "reranker": reranker,
        },
        index_generation="gen_fixture_ready",
    )

    print("--------------------------------------------------")
    print(f"       EVIDENCE EVALUATION ({split}, fixture_surrogate)")
    print("--------------------------------------------------")
    print(f"Cases Evaluated:          {report.total_cases}")
    print(f"Pinned Commit SHA:        {report.gold_commit_sha}")
    print(f"File Recall@5 (legacy):   {report.file_recall_at_5 * 100:.1f}%")
    print(f"Symbol Decl Recall:       {report.symbol_declaration_recall} (n={report.symbol_denominator})")
    print(f"Pre-Fit Group Recall:     {report.pre_fit_group_recall} (n={report.required_group_denominator})")
    print(f"Final Group Recall:       {report.final_context_group_recall} (n={report.required_group_denominator})")
    print(f"Evidence Retention Ratio: {report.evidence_retention_ratio} (n={report.evidence_retention_denominator})")
    print(f"Stale Index Reject Rate:  {report.stale_index_rejection_rate} (n={report.stale_index_denominator})")
    print("--------------------------------------------------")

    if output_json:
        out_path = Path(output_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")

    return 0


async def run_comprehensive_benchmark() -> int:
    res_quick = await run_rag_retrieval_benchmark()

    print("--------------------------------------------------")
    print("               RETRIEVAL FIXTURE RESULTS             ")
    print("--------------------------------------------------")
    print(f"Queries Evaluated:    {res_quick['total_queries']}")
    print(f"Hit Rate (@5):        {res_quick['hit_rate_at_5'] * 100:.1f}% (Target: >= 80%)")
    print(f"Precision@1:          {res_quick['precision_at_1'] * 100:.1f}% (Target: >= 70%)")
    print(f"Recall@5:             {res_quick['recall_at_5'] * 100:.1f}%")
    print(f"MRR:                  {res_quick['mrr']:.3f} (Target: >= 0.800)")
    print(f"Latency P50:          {res_quick['latency_p50_ms']} ms")
    print(f"Latency P95:          {res_quick['latency_p95_ms']} ms")
    print("--------------------------------------------------")

    rag_passed = (
        res_quick["target_hit_rate_met"]
        and res_quick["target_mrr_met"]
        and (res_quick.get("precision_at_1", 0.0) >= 0.70)
        and (res_quick.get("recall_at_5", 0.0) >= 0.80)
        and (res_quick.get("latency_p50_ms", 999.0) < 100.0)
        and (res_quick.get("latency_p95_ms", 999.0) < 250.0)
    )

    if rag_passed:
        print("[PASS] All RAG retrieval quality targets achieved.")
        return 0
    else:
        print("[FAIL] Quality targets not met.")
        return 1


async def main() -> None:
    parser = argparse.ArgumentParser(description="RAG Retrieval Benchmark Runner")
    parser.add_argument("--comprehensive", action="store_true", default=True, help="Run the retrieval fixture suite")
    parser.add_argument(
        "--mode",
        choices=("legacy", "evidence-fixtures", "evidence-integration"),
        default="legacy",
        help="Benchmark execution mode (default: legacy).",
    )
    parser.add_argument("--dataset", default=None, help="Path to evidence cases JSON dataset.")
    parser.add_argument("--split", choices=("tuning", "holdout", "all"), default="tuning")
    parser.add_argument("--pinned-commit", default=None, help="Expected git commit SHA for pinned sources.")
    parser.add_argument("--cache-mode", choices=("cold", "warm"), default="cold")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--provider", default=None)
    parser.add_argument("--reranker", choices=("none", "pytorch", "onnx"), default="none")
    parser.add_argument("--output-json", default=None, help="Optional output JSON report path.")
    args = parser.parse_args()

    if args.mode == "evidence-fixtures":
        exit_code = await run_evidence_fixtures_benchmark(
            dataset_path=args.dataset,
            split=args.split,
            pinned_commit=args.pinned_commit,
            cache_mode=args.cache_mode,
            profile=args.profile,
            provider=args.provider,
            reranker=args.reranker,
            output_json=args.output_json,
        )
    elif args.mode == "evidence-integration":
        db_url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
        if not db_url or "postgres" not in db_url.lower():
            print("[ERROR] evidence-integration mode requires TEST_DATABASE_URL/DATABASE_URL pointing to PostgreSQL+pgvector.")
            exit_code = 2
        else:
            from sqlalchemy import create_engine, text

            try:
                eng = create_engine(db_url)
                with eng.connect() as conn:
                    conn.execute(text("SELECT 1"))
                eng.dispose()
            except Exception as exc:
                print(f"[ERROR] PostgreSQL unavailable for evidence-integration mode: {exc}")
                exit_code = 2
            else:
                exit_code = await run_evidence_fixtures_benchmark(
                    dataset_path=args.dataset,
                    split=args.split,
                    pinned_commit=args.pinned_commit,
                    cache_mode=args.cache_mode,
                    profile=args.profile,
                    provider=args.provider,
                    reranker=args.reranker,
                    output_json=args.output_json,
                )
    else:
        exit_code = await run_comprehensive_benchmark()
    sys.exit(exit_code)


if __name__ == "__main__":
    asyncio.run(main())
