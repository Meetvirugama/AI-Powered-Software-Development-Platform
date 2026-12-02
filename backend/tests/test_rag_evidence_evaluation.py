"""Tests for opt-in Evidence-Level RAG Evaluation, Pinned Gold Provenance, and Legacy Compatibility."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from ai.context.chat_context import compress_chunk
from ai.llm.schemas import LLMResponse
from ai.retrieval.base import CodeChunk, Retriever
from ai.retrieval.evaluation import (
    RETRIEVAL_BENCHMARK_DATASET,
    BenchmarkQuery,
    EvidenceCase,
    EvidenceClaim,
    EvidenceRequirementGroup,
    EvidenceTarget,
    PinnedSourceLoader,
    evaluate_evidence_pipeline,
    evaluate_retriever,
    load_evidence_cases,
    merge_line_intervals,
    normalize_evidence_path,
    normalize_lf_sha256,
    score_evidence_groups,
    validate_evidence_corpus,
    verify_evidence_chunks_provenance,
)
from ai.retrieval.index_state import RepositoryIndexState


class _StaticRetriever(Retriever):
    def __init__(self, chunks: list[CodeChunk]) -> None:
        self._chunks = chunks
        self.calls = 0

    async def retrieve(self, query: str, repository_id: Any, top_k: int = 30, **kwargs: Any) -> list[CodeChunk]:
        self.calls += 1
        return list(self._chunks[:top_k])


class _StaticLLM:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        self.calls = 0
        self.provider_name = "gemini"

    async def generate(self, req: Any) -> LLMResponse:
        self.calls += 1
        return LLMResponse(
            content=json.dumps(self.payload),
            model="gemini-3.8-flash",
            input_tokens=100,
            output_tokens=40,
            latency_ms=2.0,
            provider="gemini",
        )


def _snapshot_loader(files: dict[str, str]) -> PinnedSourceLoader:
    return PinnedSourceLoader(file_overrides=files)


def _make_target(
    tid: str,
    path: str,
    start: int,
    end: int,
    content: str,
    *,
    symbol_name: str | None = None,
    decl_start: int | None = None,
    decl_end: int | None = None,
) -> EvidenceTarget:
    lines = content.replace("\r\n", "\n").split("\n")
    span_txt = "\n".join(lines[start - 1 : end])
    decl_sha = None
    if decl_start is not None and decl_end is not None:
        decl_sha = normalize_lf_sha256("\n".join(lines[decl_start - 1 : decl_end]))
    return EvidenceTarget(
        target_id=tid,
        file_path=normalize_evidence_path(path),
        start_line=start,
        end_line=end,
        source_sha256=normalize_lf_sha256(span_txt),
        symbol_name=symbol_name,
        declaration_start_line=decl_start,
        declaration_end_line=decl_end,
        declaration_sha256=decl_sha,
    )


def _make_case(
    *,
    case_id: str,
    question: str,
    category: str,
    split: str,
    groups: list[EvidenceRequirementGroup],
    expected_outcome: str = "answerable",
    expected_status: str = "completed",
    controlled_inputs: dict[str, Any] | None = None,
    prohibited_claims: list[str] | None = None,
) -> EvidenceCase:
    exp_files = sorted({t.file_path for g in groups for t in g.targets})
    return EvidenceCase(
        case_id=case_id,
        question=question,
        primary_category=category,
        tags=[category],
        split=split,
        group_id=f"grp_{case_id}",
        commit_sha="testsha123",
        expected_outcome=expected_outcome,
        expected_status=expected_status,
        benchmark_query=BenchmarkQuery(
            id=case_id,
            query=question,
            intent="conceptual",
            category=category,
            expected_files=exp_files,
            relevance_grades={fp: 3 for fp in exp_files},
        ),
        required_groups=groups,
        controlled_inputs=controlled_inputs or {},
        prohibited_claims=prohibited_claims or [],
    )


def test_reviewed_corpus_fixture_schema_splits_and_pinned_hashes() -> None:
    """Validate reviewed 24-case fixture: 16 tuning / 8 held-out, zero leakage, pinned git hashes match."""
    cases, meta = load_evidence_cases()
    assert len(cases) == 24
    assert meta["commit_sha"]

    tuning = [c for c in cases if c.split == "tuning"]
    holdout = [c for c in cases if c.split == "holdout"]
    assert len(tuning) == 16
    assert len(holdout) == 8

    # All 8 primary categories appear in both tuning and holdout with zero group_id leakage
    assert {c.primary_category for c in tuning} == {c.primary_category for c in holdout}
    assert len({c.primary_category for c in tuning}) == 8
    assert not ({c.group_id for c in tuning} & {c.group_id for c in holdout})

    validate_evidence_corpus(cases, source_loader=PinnedSourceLoader())


def test_path_normalization_crlf_stability_and_tampered_sha_failure() -> None:
    assert normalize_evidence_path("./backend\\ai/pipeline.py") == "backend/ai/pipeline.py"
    with pytest.raises(ValueError):
        normalize_evidence_path("../escape.py")
    with pytest.raises(ValueError):
        normalize_evidence_path("/abs/path.py")

    assert normalize_lf_sha256("a\r\nb\r\n") == normalize_lf_sha256("a\nb\n")

    src = "def alpha():\n    return 1\n"
    loader = _snapshot_loader({"pkg/mod.py": src})
    good_target = _make_target("T1", "pkg/mod.py", 1, 2, src)
    bad_target = EvidenceTarget(
        target_id="T1",
        file_path="pkg/mod.py",
        start_line=1,
        end_line=2,
        source_sha256="0" * 64,
    )
    good_case = _make_case(
        case_id="C1",
        question="Q",
        category="symbol_lookup",
        split="tuning",
        groups=[EvidenceRequirementGroup(group_id="G1", targets=[good_target])],
    )
    validate_evidence_corpus([good_case], source_loader=loader)

    bad_case = _make_case(
        case_id="C1",
        question="Q",
        category="symbol_lookup",
        split="tuning",
        groups=[EvidenceRequirementGroup(group_id="G1", targets=[bad_target])],
    )
    with pytest.raises(ValueError, match="SHA mismatch"):
        validate_evidence_corpus([bad_case], source_loader=loader)


@pytest.mark.asyncio
async def test_right_file_wrong_symbol_and_declaration_without_body() -> None:
    """Right-file wrong-symbol keeps file Recall@5=1.0 while evidence recall=0.0; decl != body."""
    src = "\n".join([
        "def unrelated_helper():",        # 1
        "    return 'noise'",             # 2
        "",                               # 3
        "def critical_operation(flag):",  # 4  <- declaration
        "    if flag:",                   # 5  <- body
        "        return 42",              # 6  <- body
        "    return 0",                   # 7
    ])
    loader = _snapshot_loader({"pkg/ops.py": src})
    repo_id = uuid4()
    target = _make_target(
        "T_CRIT",
        "pkg/ops.py",
        4,
        7,
        src,
        symbol_name="critical_operation",
        decl_start=4,
        decl_end=4,
    )
    case = _make_case(
        case_id="C_OPS",
        question="Explain critical_operation",
        category="symbol_lookup",
        split="tuning",
        groups=[EvidenceRequirementGroup(group_id="G_CRIT", targets=[target])],
    )

    # 1. Right file, wrong symbol (lines 1-2 only)
    wrong_sym_chunk = CodeChunk(
        id=uuid4(),
        repository_id=repo_id,
        file_id=uuid4(),
        symbol_id=uuid4(),
        content="\n".join(src.splitlines()[0:2]),
        token_count=6,
        start_line=1,
        end_line=2,
        content_hash="h1",
        score=0.95,
        file_path="pkg/ops.py",
    )
    rep_wrong = await evaluate_evidence_pipeline(
        [case],
        retriever=_StaticRetriever([wrong_sym_chunk]),
        repository_id=repo_id,
        source_loader=loader,
    )
    assert rep_wrong.file_recall_at_5 == 1.0
    assert rep_wrong.file_mrr == 1.0
    assert rep_wrong.file_precision_at_1 == 1.0
    assert rep_wrong.symbol_declaration_recall == 0.0
    assert rep_wrong.pre_fit_group_recall == 0.0
    assert rep_wrong.evidence_retention_ratio is None  # pre-fit denominator == 0

    # 2. Right declaration (line 4), missing critical branch body (lines 5-7 absent)
    decl_only_chunk = CodeChunk(
        id=uuid4(),
        repository_id=repo_id,
        file_id=uuid4(),
        symbol_id=uuid4(),
        content=src.splitlines()[3],
        token_count=4,
        start_line=4,
        end_line=4,
        content_hash="h2",
        score=0.95,
        file_path="pkg/ops.py",
    )
    rep_decl = await evaluate_evidence_pipeline(
        [case],
        retriever=_StaticRetriever([decl_only_chunk]),
        repository_id=repo_id,
        source_loader=loader,
    )
    assert rep_decl.symbol_declaration_recall == 1.0
    assert rep_decl.pre_fit_group_recall == 0.0
    assert rep_decl.line_coverage == pytest.approx(0.25)


@pytest.mark.asyncio
async def test_interval_unions_or_and_groups_and_uuid_stability() -> None:
    """Adjacent chunks earn full credit; 1-line gaps fail strict group recall; OR vs AND groups & UUID stability."""
    file_a = "\n".join(f"a_line_{i} = {i}" for i in range(1, 11))
    file_b = "\n".join(f"b_line_{i} = {i}" for i in range(1, 11))
    loader = _snapshot_loader({"a.py": file_a, "b.py": file_b})
    repo_id = uuid4()

    t_a1 = _make_target("TA1", "a.py", 1, 6, file_a)
    t_a_alt = _make_target("TA_ALT", "a.py", 8, 10, file_a)
    t_b = _make_target("TB", "b.py", 1, 4, file_b)

    case_multi = _make_case(
        case_id="C_MULTI",
        question="Trace a.py and b.py",
        category="multi_file_flow",
        split="tuning",
        groups=[
            EvidenceRequirementGroup(group_id="GA", targets=[t_a1, t_a_alt]),
            EvidenceRequirementGroup(group_id="GB", targets=[t_b]),
        ],
    )

    lines_a = file_a.splitlines()
    lines_b = file_b.splitlines()
    # Adjacent split on a.py (1-3 and 4-6) + duplicate (1-3), missing b.py -> group recall 0.5 (1/2)!
    chunks_half = [
        CodeChunk(id=uuid4(), repository_id=repo_id, file_id=uuid4(), symbol_id=uuid4(), content="\n".join(lines_a[0:3]), token_count=6, start_line=1, end_line=3, content_hash="1", score=0.9, file_path="a.py"),
        CodeChunk(id=uuid4(), repository_id=repo_id, file_id=uuid4(), symbol_id=uuid4(), content="\n".join(lines_a[0:3]), token_count=6, start_line=1, end_line=3, content_hash="1", score=0.9, file_path="a.py"),
        CodeChunk(id=uuid4(), repository_id=repo_id, file_id=uuid4(), symbol_id=uuid4(), content="\n".join(lines_a[3:6]), token_count=6, start_line=4, end_line=6, content_hash="2", score=0.8, file_path="a.py"),
    ]
    rep_half = await evaluate_evidence_pipeline(
        [case_multi], retriever=_StaticRetriever(chunks_half), repository_id=repo_id, source_loader=loader
    )
    assert rep_half.pre_fit_group_recall == 0.5

    # 1-line gap in a.py (1-2 and 4-6, skipping line 3) + full b.py (1-4) -> only GB satisfied (0.5)
    chunks_gap = [
        CodeChunk(id=uuid4(), repository_id=repo_id, file_id=uuid4(), symbol_id=uuid4(), content="\n".join(lines_a[0:2]), token_count=4, start_line=1, end_line=2, content_hash="g1", score=0.9, file_path="a.py"),
        CodeChunk(id=uuid4(), repository_id=repo_id, file_id=uuid4(), symbol_id=uuid4(), content="\n".join(lines_a[3:6]), token_count=6, start_line=4, end_line=6, content_hash="g2", score=0.85, file_path="a.py"),
        CodeChunk(id=uuid4(), repository_id=repo_id, file_id=uuid4(), symbol_id=uuid4(), content="\n".join(lines_b[0:4]), token_count=8, start_line=1, end_line=4, content_hash="b1", score=0.8, file_path="b.py"),
    ]
    rep_gap = await evaluate_evidence_pipeline(
        [case_multi], retriever=_StaticRetriever(chunks_gap), repository_id=repo_id, source_loader=loader
    )
    assert rep_gap.pre_fit_group_recall == 0.5

    # Reindexing same content with different chunk/symbol UUIDs via OR substitute t_a_alt + t_b -> 1.0 identically
    chunks_reindexed_1 = [
        CodeChunk(id=uuid4(), repository_id=repo_id, file_id=uuid4(), symbol_id=uuid4(), content="\n".join(lines_a[7:10]), token_count=6, start_line=8, end_line=10, content_hash="x", score=0.9, file_path="a.py"),
        CodeChunk(id=uuid4(), repository_id=repo_id, file_id=uuid4(), symbol_id=uuid4(), content="\n".join(lines_b[0:4]), token_count=8, start_line=1, end_line=4, content_hash="y", score=0.8, file_path="b.py"),
    ]
    chunks_reindexed_2 = [
        CodeChunk(id=uuid4(), repository_id=repo_id, file_id=uuid4(), symbol_id=uuid4(), content="\n".join(lines_a[7:10]), token_count=6, start_line=8, end_line=10, content_hash="x", score=0.9, file_path="a.py"),
        CodeChunk(id=uuid4(), repository_id=repo_id, file_id=uuid4(), symbol_id=uuid4(), content="\n".join(lines_b[0:4]), token_count=8, start_line=1, end_line=4, content_hash="y", score=0.8, file_path="b.py"),
    ]
    rep_1 = await evaluate_evidence_pipeline([case_multi], retriever=_StaticRetriever(chunks_reindexed_1), repository_id=repo_id, source_loader=loader)
    rep_2 = await evaluate_evidence_pipeline([case_multi], retriever=_StaticRetriever(chunks_reindexed_2), repository_id=repo_id, source_loader=loader)
    assert rep_1.pre_fit_group_recall == rep_2.pre_fit_group_recall == 1.0
    assert rep_1.final_context_group_recall == rep_2.final_context_group_recall == 1.0


@pytest.mark.asyncio
async def test_fit_time_loss_and_truncated_end_line_provenance_rejection() -> None:
    """Deliberate tiny context window causes fit-time loss; untruthful end_line receives zero phantom credit."""
    src_a = "\n".join(f"def fa_{i}(): return {i}" for i in range(1, 21))
    src_b = "\n".join(f"def fb_{i}(): return {i}" for i in range(1, 21))
    loader = _snapshot_loader({"mod_a.py": src_a, "mod_b.py": src_b})
    repo_id = uuid4()

    # Fake truncated chunk with stale end_line=20 despite only 3 lines in content -> zero credit!
    spoof_trunc = CodeChunk(
        id=uuid4(),
        repository_id=repo_id,
        file_id=uuid4(),
        symbol_id=uuid4(),
        content="\n".join(src_a.splitlines()[:3]),
        token_count=10,
        start_line=1,
        end_line=20,
        content_hash="fake",
        score=0.9,
        file_path="mod_a.py",
    )
    verified, diags = verify_evidence_chunks_provenance([spoof_trunc], source_loader=loader, commit_sha="s")
    assert verified == {}
    assert diags and diags[0]["reason"] == "content_or_truncation_mismatch"

    # Real fit-time loss via RAGPipeline._prepare_chat with tight max_context_tokens
    case = _make_case(
        case_id="C_FIT",
        question="Explain both fa and fb",
        category="multi_file_flow",
        split="tuning",
        groups=[
            EvidenceRequirementGroup(group_id="G_A", targets=[_make_target("TA", "mod_a.py", 1, 15, src_a)]),
            EvidenceRequirementGroup(group_id="G_B", targets=[_make_target("TB", "mod_b.py", 1, 15, src_b)]),
        ],
        controlled_inputs={"max_context_tokens": 1_350, "reserved_output_tokens": 100},
    )
    chunk_a = CodeChunk(id=uuid4(), repository_id=repo_id, file_id=uuid4(), symbol_id=uuid4(), content="\n".join(src_a.splitlines()[:15]), token_count=90, start_line=1, end_line=15, content_hash="ha", score=0.95, file_path="mod_a.py")
    chunk_b = CodeChunk(id=uuid4(), repository_id=repo_id, file_id=uuid4(), symbol_id=uuid4(), content="\n".join(src_b.splitlines()[:15]), token_count=90, start_line=1, end_line=15, content_hash="hb", score=0.70, file_path="mod_b.py")

    rep_fit = await evaluate_evidence_pipeline(
        [case],
        retriever=_StaticRetriever([chunk_a, chunk_b]),
        repository_id=repo_id,
        source_loader=loader,
    )
    assert rep_fit.pre_fit_group_recall == 1.0
    assert rep_fit.final_context_group_recall is not None and rep_fit.final_context_group_recall < 1.0
    assert rep_fit.evidence_retention_ratio is not None and rep_fit.evidence_retention_ratio < 1.0
    assert "G_B" in rep_fit.case_results[0].missing_requirement_ids_final


@pytest.mark.asyncio
async def test_citation_spoof_abstention_stale_index_and_legacy_compatibility() -> None:
    """Verify citation strict vs overlap distinction, abstention, stale index blocking, and legacy evaluator intact."""
    src = "\n".join(f"line_{i} = {i}" for i in range(1, 21))
    loader = _snapshot_loader({"pkg/target.py": src})
    repo_id = uuid4()
    lines = src.splitlines()
    supplied = CodeChunk(
        id=uuid4(),
        repository_id=repo_id,
        file_id=uuid4(),
        symbol_id=uuid4(),
        content="\n".join(lines[0:5]),
        token_count=15,
        start_line=1,
        end_line=5,
        content_hash="h",
        score=0.95,
        file_path="pkg/target.py",
    )

    target = _make_target("T1", "pkg/target.py", 1, 5, src)
    # 1. Partial-outside citation (L3-10 overlaps L1-5 -> overlap_valid=1.0, strict_containment=0.0!)
    case_partial = _make_case(
        case_id="C_PARTIAL",
        question="Explain target",
        category="citation_spoof",
        split="tuning",
        groups=[EvidenceRequirementGroup(group_id="G1", targets=[target])],
    )
    llm_partial = _StaticLLM({
        "answer": "Uses line_3 to line_10.",
        "sources": [{"file": "pkg/target.py", "start_line": 3, "end_line": 10}],
        "confidence": "high",
    })
    rep_partial = await evaluate_evidence_pipeline(
        [case_partial], retriever=_StaticRetriever([supplied]), repository_id=repo_id, source_loader=loader, llm_gateway=llm_partial
    )
    assert rep_partial.citation_overlap_validity_rate == 1.0
    assert rep_partial.citation_strict_containment_rate == 0.0

    # 2. Insufficient source abstention & stale-index fail-closed
    case_insuff = _make_case(
        case_id="C_INSUFF",
        question="Where is Cassandra config?",
        category="insufficient_evidence",
        split="tuning",
        groups=[],
        expected_outcome="insufficient_source",
        expected_status="no_match",
    )
    case_stale = _make_case(
        case_id="C_STALE",
        question="Explain target while syncing",
        category="stale_index",
        split="holdout",
        groups=[EvidenceRequirementGroup(group_id="G1", targets=[target])],
        expected_outcome="index_unavailable",
        expected_status="index_not_ready",
    )

    def _reader_factory(case: EvidenceCase) -> Any:
        async def _reader(_rid: Any) -> RepositoryIndexState:
            if case.case_id == "C_STALE":
                return RepositoryIndexState(repository_id=repo_id, sync_status="SYNCING", active_index_generation="syncing_1")
            return RepositoryIndexState(repository_id=repo_id, sync_status="SYNCED", active_index_generation="gen_ok", last_indexed_commit_sha="sha1")
        return _reader

    llm_unused = _StaticLLM({"answer": "Should not run", "sources": [], "confidence": "high"})
    rep_mixed = await evaluate_evidence_pipeline(
        [case_insuff, case_stale],
        retriever=_StaticRetriever([]),
        repository_id=repo_id,
        source_loader=loader,
        llm_gateway=llm_unused,
        state_reader_factory=_reader_factory,
    )
    assert llm_unused.calls == 0
    assert rep_mixed.abstention_accuracy == 1.0
    assert rep_mixed.stale_index_rejection_rate == 1.0

    # 3. Legacy evaluate_retriever remains identical on BenchmarkQuery
    legacy_q = RETRIEVAL_BENCHMARK_DATASET[0]
    legacy_report = await evaluate_retriever(
        _StaticRetriever([
            CodeChunk(
                id=uuid4(),
                repository_id=repo_id,
                file_id=uuid4(),
                symbol_id=None,
                content="# only file matches",
                token_count=3,
                start_line=1,
                end_line=1,
                content_hash="x",
                score=0.9,
                file_path=legacy_q.expected_files[0],
            )
        ]),
        [legacy_q],
        repo_id,
    )
    assert legacy_report.recall_at_5 == 1.0
    assert legacy_report.mrr == 1.0


def test_benchmark_rag_opt_in_evidence_cli_smoke(tmp_path: Path) -> None:
    """Verify opt-in --mode evidence-fixtures runs cleanly and writes output JSON artifact."""
    repo_root = Path(__file__).resolve().parents[2]
    out_file = tmp_path / "evidence_report.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(repo_root / "backend" / "scripts" / "benchmark_rag.py"),
            "--mode",
            "evidence-fixtures",
            "--split",
            "tuning",
            "--output-json",
            str(out_file),
        ],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["total_cases"] == 16
    assert data["source_backend"] == "fixture_surrogate"
    assert data["symbol_denominator"] > 0
    assert data["required_group_denominator"] > 0
