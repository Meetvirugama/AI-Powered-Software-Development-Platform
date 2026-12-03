"""Comprehensive mutant-killing tests for Backend Batch 3 modules.

Targets:
- ai.retrieval.fusion
- app.services.review_validation_service
- app.services.review_deduplication_service
- app.services.test_mutation_service
- sandbox.command_runner
"""

from __future__ import annotations

import ast
import io
import uuid

import pytest

from ai.retrieval.base import CodeChunk
from ai.retrieval.fusion import (
    CONCEPTUAL,
    CONFIGURATION_LOOKUP,
    DEBUGGING,
    EXACT_SYMBOL,
    IMPACT_ANALYSIS,
    PATH_LOOKUP,
    TEST_GENERATION,
    QueryIntent,
    RRFFusion,
)
from app.services.review_deduplication_service import ReviewDeduplicationService
from app.services.review_validation_service import ReviewValidationService
from app.services.test_mutation_service import (
    MutationTestingService,
    _ASTArithmeticMutator,
    _ASTComparisonMutator,
    _ASTConstantMutator,
    _ASTLogicalMutator,
)
from sandbox.command_runner import (
    WorkspaceCommandRunner,
    _drain_and_capture_stream,
    filter_custom_env,
    kill_process_tree,
)
from sandbox.exceptions import WorkspacePolicyViolationError


def _make_chunk(
    cid: uuid.UUID | None = None,
    *,
    file_path: str = "src/a.py",
    content: str = "def f(): pass",
    start_line: int = 1,
    end_line: int = 2,
    content_hash: str = "h1",
    vector_similarity: float | None = None,
    lexical_rank: float | None = None,
    graph_score: float | None = None,
    importance_score: float | None = None,
) -> CodeChunk:
    return CodeChunk(
        id=cid or uuid.uuid4(),
        repository_id=uuid.uuid4(),
        file_id=uuid.uuid4(),
        symbol_id=None,
        content=content,
        token_count=5,
        start_line=start_line,
        end_line=end_line,
        content_hash=content_hash,
        score=0.5,
        file_path=file_path,
        vector_similarity=vector_similarity,
        lexical_rank=lexical_rank,
        graph_score=graph_score,
        importance_score=importance_score,
    )


# ---------------------------------------------------------------------------
# 1. ai.retrieval.fusion
# ---------------------------------------------------------------------------


def test_fusion_query_intent_equality_detection_and_scoring():
    # QueryIntent.__eq__ & __hash__ (kills L52-L60)
    assert EXACT_SYMBOL == "symbol"
    assert EXACT_SYMBOL == "exact_symbol"
    assert QueryIntent("symbol") == "exact_symbol"
    assert QueryIntent("symbol") == "symbol"
    assert not (EXACT_SYMBOL == "conceptual")
    assert not (QueryIntent("symbol") == "conceptual")
    assert hash(EXACT_SYMBOL) == hash("exact_symbol")

    # detect_query_intent all branches (kills L130-L155)
    assert RRFFusion.detect_query_intent("") == CONCEPTUAL
    assert RRFFusion.detect_query_intent("   ") == CONCEPTUAL
    assert RRFFusion.detect_query_intent("generate unit tests for auth") == TEST_GENERATION
    assert RRFFusion.detect_query_intent("what calls verify_token") == IMPACT_ANALYSIS
    assert RRFFusion.detect_query_intent("why does login fail with traceback") == DEBUGGING
    assert RRFFusion.detect_query_intent("where is database url configured") == CONFIGURATION_LOOKUP
    assert RRFFusion.detect_query_intent("open src/app/auth.py") == PATH_LOOKUP
    assert RRFFusion.detect_query_intent("which file has src/app/auth.py") != PATH_LOOKUP
    assert RRFFusion.detect_query_intent("where is AuthMiddleware defined?") == EXACT_SYMBOL
    assert RRFFusion.detect_query_intent("one two three four `MyClass` five") == EXACT_SYMBOL
    assert RRFFusion.detect_query_intent("one two three four five foo_bar") == CONCEPTUAL

    fusion = RRFFusion()
    c1 = _make_chunk(vector_similarity=0.9, importance_score=0.2)
    c1_lex = _make_chunk(c1.id, lexical_rank=0.8, graph_score=0.4, importance_score=0.8)
    c2 = _make_chunk(vector_similarity=0.7, importance_score=0.0)

    # Validation errors (kills L173, L177, L183)
    with pytest.raises(ValueError):
        fusion.fuse([c1], k=0)
    with pytest.raises(ValueError):
        fusion.fuse([c1], weights=[1.0, 2.0])
    with pytest.raises(ValueError):
        fusion.fuse([c1], weights=[-0.5])
    with pytest.raises(ValueError):
        fusion.fuse([c1], weights=[float("nan")])

    # Zero-weight source is skipped (kills L190)
    zero_res = fusion.fuse([c1], [c2], weights=[0.0, 1.0])
    assert [c.id for c in zero_res] == [c2.id]

    # Multi-source merge preserves vector/lexical/graph/max importance_score & computes exact RRF score
    fused = fusion.fuse([c1, c2], [c1_lex], k=60, top_n=2, weights=[1.0, 2.0])
    assert fused[0].id == c1.id
    assert fused[0].vector_similarity == 0.9
    assert fused[0].lexical_rank == 0.8
    assert fused[0].graph_score == 0.4
    assert fused[0].importance_score == 0.8
    expected_c1_score = round((1.0 / 61) + (2.0 / 61) + (0.01 / 61) * 0.8, 6)
    assert fused[0].score == expected_c1_score
    assert fused[0].rrf_score == expected_c1_score

    # Adaptive fusion with and without graph_results + custom_weights
    a1 = fusion.fuse_adaptive("verify_token", [c1], [c2], [c1], top_n=2)
    assert len(a1) == 2
    a2 = fusion.fuse_adaptive("plain concept", [c1], [c2], None, top_n=1, custom_weights={"conceptual": {"vector": 2.0, "lexical": 0.5}})
    assert [c.id for c in a2] == [c1.id]

    # deduplicate_chunks: empty, top_n <= 0, span & hash dedup, provenance merge, top_n cap
    assert RRFFusion.deduplicate_chunks([]) == []
    assert RRFFusion.deduplicate_chunks([c1], top_n=0) == []
    dup_base = _make_chunk(file_path="src\\x.py", content="x = 1", start_line=1, end_line=2, content_hash="hx", vector_similarity=0.7, importance_score=0.3)
    dup_same_span = _make_chunk(file_path="src/x.py", content="  x = 1  ", start_line=1, end_line=2, content_hash="other", lexical_rank=0.9, graph_score=0.5, importance_score=0.9)
    dup_same_hash = _make_chunk(file_path="src/x.py", content="x = 1", start_line=10, end_line=12, content_hash="hx")
    unique_other = _make_chunk(file_path="src/y.py", content="y = 2", start_line=1, end_line=2, content_hash="hy")
    unique_third = _make_chunk(file_path="src/z.py", content="z = 3", start_line=1, end_line=2, content_hash="hz")

    deduped = RRFFusion.deduplicate_chunks([dup_base, dup_same_span, dup_same_hash, unique_other, unique_third], top_n=2)
    assert len(deduped) == 2
    assert deduped[0].vector_similarity == 0.7
    assert deduped[0].lexical_rank == 0.9
    assert deduped[0].graph_score == 0.5
    assert deduped[0].importance_score == 0.9
    assert deduped[1].file_path == "src/y.py"


# ---------------------------------------------------------------------------
# 2. app.services.review_validation_service
# ---------------------------------------------------------------------------


def test_review_validation_service_all_boundaries():
    svc = ReviewValidationService()
    assert svc.__test__ is False

    # Missing file_path
    ok, reason = svc.validate_finding({"evidence": "long enough evidence snippet"})
    assert ok is False and reason == "Missing file path"

    # Unsafe traversal path
    ok, reason = svc.validate_finding({"file_path": "../secret.py", "evidence": "long enough evidence"})
    assert ok is False and "Unsafe file path" in (reason or "")

    # allowed_paths rejection
    ok, reason = svc.validate_finding({"file_path": "a.py", "evidence": "long enough evidence"}, allowed_paths={"b.py"})
    assert ok is False and "not present" in (reason or "")

    # Invalid start_line: non-int, 0, negative
    for bad_line in ("10", 0, -5):
        ok, reason = svc.validate_finding({"file_path": "a.py", "start_line": bad_line, "evidence": "long enough evidence"})
        assert ok is False and "Invalid start_line" in (reason or "")

    # file_line_counts boundary: max_lines + 500 valid, max_lines + 501 invalid, max_lines == 0 ignored
    ok_edge, _ = svc.validate_finding({"file_path": "a.py", "start_line": 510, "evidence": "long enough evidence"}, file_line_counts={"a.py": 10})
    assert ok_edge is True
    ok_over, reason_over = svc.validate_finding({"file_path": "a.py", "start_line": 511, "evidence": "long enough evidence"}, file_line_counts={"a.py": 10})
    assert ok_over is False and "exceeds file length" in (reason_over or "")
    ok_zero_max, _ = svc.validate_finding({"file_path": "a.py", "start_line": 999, "evidence": "long enough evidence"}, file_line_counts={"a.py": 0})
    assert ok_zero_max is True

    # Evidence length boundary: 9 fails, 10 passes (and description/message fallback)
    ok9, _ = svc.validate_finding({"file_path": "a.py", "evidence": "123456789"})
    assert ok9 is False
    ok10, _ = svc.validate_finding({"file_path": "a.py", "description": "1234567890"})
    assert ok10 is True
    ok_msg, _ = svc.validate_finding({"file_path": "a.py", "message": "1234567890"})
    assert ok_msg is True

    # assess_evidence_level exact boundaries
    assert svc.assess_evidence_level({"is_uncertain": True, "evidence": "x" * 30}) == "NEEDS_CONTEXT"
    assert svc.assess_evidence_level({"source_type": "STATIC", "evidence": "x" * 20}) == "PROVEN"
    assert svc.assess_evidence_level({"source_type": "STATIC", "evidence": "x" * 19, "confidence": "low"}) == "SUSPECTED"
    assert svc.assess_evidence_level({"source_type": "AI", "confidence": "high", "evidence": "x" * 25}, is_changed_line=True) == "STRONG"
    assert svc.assess_evidence_level({"source_type": "AI", "confidence": "medium", "evidence": "x" * 12}, is_changed_line=True) == "STRONG"
    assert svc.assess_evidence_level({"source_type": "AI", "confidence": "medium", "evidence": "x" * 12}, is_changed_line=False) == "SUSPECTED"
    assert svc.assess_evidence_level({"source_type": "AI", "confidence": "low", "evidence": "x" * 30}, is_changed_line=True) == "SUSPECTED"

    # evaluate_quality_gate full partition
    findings = [
        {"file_path": "a.py", "start_line": 5, "confidence": "high", "source_type": "STATIC", "evidence": "x" * 25},
        {"file_path": "a.py", "start_line": 99, "confidence": "high", "source_type": "STATIC", "evidence": "x" * 25},
        {"file_path": "other.py", "start_line": 1, "confidence": "medium", "source_type": "AI", "evidence": "x" * 25},
        {"file_path": "a.py", "start_line": 5, "confidence": "low", "source_type": "AI", "evidence": "x" * 25},
        {"file_path": "", "evidence": "short"},
    ]
    res = svc.evaluate_quality_gate(
        findings,
        changed_lines_by_file={"a.py": {5}},
        min_confidence="medium",
        changed_lines_only=True,
        max_publishable=1,
    )
    assert res.total_analyzed == 5
    assert res.rejected_count == 1
    assert len(res.platform_findings) == 4
    assert res.publishable_count == 1
    assert res.platform_findings[1]["is_changed_line"] is False
    assert res.platform_findings[2]["is_changed_line"] is False
    assert res.platform_findings[3]["is_uncertain"] is True

    # changed_lines_only=False publishes unchanged PROVEN finding too
    res_all = svc.evaluate_quality_gate(
        findings[:2],
        changed_lines_by_file={"a.py": {5}},
        changed_lines_only=False,
        max_publishable=5,
    )
    assert res_all.publishable_count == 2


# ---------------------------------------------------------------------------
# 3. app.services.review_deduplication_service
# ---------------------------------------------------------------------------


def test_review_deduplication_service_all_merge_and_filter_paths():
    svc = ReviewDeduplicationService()
    assert svc.__test__ is False

    # compute_fingerprint: rule_id vs 'none' fallback to title, repository_id distinction
    fp_rule = svc.compute_fingerprint({"file_path": "a.py", "category": "sec", "rule_id": "B101", "title": "T1", "evidence": "a  b"}, repository_id="r1")
    fp_rule_r2 = svc.compute_fingerprint({"file_path": "a.py", "category": "sec", "rule_id": "B101", "title": "T2", "evidence": "a b"}, repository_id="r2")
    assert fp_rule != fp_rule_r2
    fp_none = svc.compute_fingerprint({"file_path": "a.py", "category": "sec", "rule_id": "none", "title": "Same Title", "evidence": "ev"})
    fp_no_rule = svc.compute_fingerprint({"file_path": "a.py", "category": "sec", "title": "same title", "evidence": "ev"})
    assert fp_none == fp_no_rule

    # _is_same_root_cause: rule_id in metadata, target_symbol, evidence substring, title token overlap >= 0.5 vs < 0.5
    assert svc._is_same_root_cause({"finding_metadata": {"rule_id": "R1"}}, {"rule_id": "r1"}) is True
    assert svc._is_same_root_cause({"target_symbol": "foo"}, {"source_reference": {"symbol_name": "foo"}}) is True
    assert svc._is_same_root_cause({"evidence": "cursor.execute(q)"}, {"evidence": "db.cursor.execute(q) here"}) is True
    assert svc._is_same_root_cause({"evidence": "db.cursor.execute(q) here"}, {"evidence": "cursor.execute(q)"}) is True
    assert svc._is_same_root_cause({"title": "null deref in auth"}, {"title": "null deref in login"}) is True  # 3/4 = 0.75 >= 0.5
    assert svc._is_same_root_cause({"title": "alpha beta"}, {"title": "alpha gamma"}) is True  # 1/2 = 0.5 >= 0.5
    assert svc._is_same_root_cause({"title": "alpha beta gamma"}, {"title": "alpha delta epsilon"}) is False  # 1/3 < 0.5

    # deduplicate_intra_run: exact duplicate merge + near-duplicate (<= 2 lines) merge + > 2 lines kept separate
    f1 = {"file_path": "a.py", "start_line": 10, "category": "sec", "severity": "LOW", "confidence": "low", "source_type": "STATIC", "rule_id": "B1", "title": "Eval", "evidence": "eval(x)"}
    f1_exact = {"file_path": "a.py", "start_line": 10, "category": "sec", "severity": "HIGH", "confidence": "high", "source_type": "AI", "rule_id": "B1", "title": "Eval", "evidence": "eval(x)", "suggested_fix": "use ast.literal_eval"}
    f1_near = {"file_path": "a.py", "start_line": 12, "category": "sec", "severity": "CRITICAL", "confidence": "medium", "source_type": "STATIC", "rule_id": "B1", "title": "Eval near", "evidence": "eval(y)", "suggested_fix": "should not overwrite"}
    f_far = {"file_path": "a.py", "start_line": 13, "category": "sec", "severity": "MEDIUM", "confidence": "medium", "source_type": "AI", "rule_id": "B1", "title": "Eval far", "evidence": "eval(z)"}

    deduped = svc.deduplicate_intra_run([f1, f1_exact, f1_near, f_far], repository_id="r1")
    assert len(deduped) == 2
    assert deduped[0]["severity"] == "CRITICAL"
    assert deduped[0]["confidence"] == "high"
    assert deduped[0]["source_type"] == "COMBINED"
    assert deduped[0]["suggested_fix"] == "use ast.literal_eval"
    assert deduped[1]["start_line"] == 13

    # filter_against_existing_pr_comments
    candidates = [
        {"path": "a.py", "line": 10, "body": "dup1"},
        {"path": "b.py", "line": 20, "body": "dup2"},
        {"path": "c.py", "line": 30, "body": "keep"},
    ]
    assert svc.filter_against_existing_pr_comments(candidates, []) == candidates
    existing = [{"path": "a.py", "line": 10}, {"path": "b.py", "original_line": 20}]
    filtered = svc.filter_against_existing_pr_comments(candidates, existing)
    assert [c["body"] for c in filtered] == ["keep"]


# ---------------------------------------------------------------------------
# 4. app.services.test_mutation_service
# ---------------------------------------------------------------------------


def test_mutation_testing_service_ast_mutators_and_generation():
    svc = MutationTestingService()
    assert svc.__test__ is False
    assert svc.generate_mutants("def broken(:\n") == []

    # Direct AST mutators: non-matching target_line leaves unchanged; matching mutates exactly once
    sample = "x = a == b\ny = c > d\nz = 1 + 2\nw = 3 * 4\nf = True\ng = False\nh = p and q\nk = r or s\n"
    for cls, match_line, no_match_line in (
        (_ASTComparisonMutator, 1, 99),
        (_ASTArithmeticMutator, 3, 99),
        (_ASTConstantMutator, 5, 99),
        (_ASTLogicalMutator, 7, 99),
    ):
        m_none = cls(target_line=no_match_line)
        t_none = m_none.visit(ast.parse(sample))
        assert m_none.mutated is False
        assert ast.unparse(t_none) == ast.unparse(ast.parse(sample))

        m_hit = cls(target_line=match_line)
        t_hit = m_hit.visit(ast.parse(sample))
        assert m_hit.mutated is True
        assert ast.unparse(t_hit) != ast.unparse(ast.parse(sample))

        # target_line=None mutates only the first eligible node (kills `if self.mutated: return node` -> None)
        m_any = cls(target_line=None)
        t_any = m_any.visit(ast.parse(sample))
        assert m_any.mutated is True
        assert ast.unparse(t_any) != ""

    mutants = svc.generate_mutants(sample, max_mutants=4)
    assert len(mutants) == 4
    assert [m.mutant_id for m in mutants] == ["MUT-001", "MUT-002", "MUT-003", "MUT-004"]
    assert all(m.full_source != sample for m in mutants)


# ---------------------------------------------------------------------------
# 5. sandbox.command_runner
# ---------------------------------------------------------------------------


def test_command_runner_env_drain_kill_and_validation(monkeypatch):
    assert filter_custom_env(None) == {}
    assert filter_custom_env({}) == {}
    filtered = filter_custom_env({"NODE_ENV": "test", "PYTHONUNBUFFERED": "1", "AWS_SECRET_ACCESS_KEY": "secret"})
    assert filtered == {"NODE_ENV": "test", "PYTHONUNBUFFERED": "1"}

    # kill_process_tree ignores non-positive pids safely (mock os.kill/killpg so mutations never signal the host process group!)
    kill_calls: list[tuple[str, int, int]] = []
    monkeypatch.setattr("sandbox.command_runner.os.killpg", lambda pgid, sig: kill_calls.append(("killpg", pgid, sig)))
    monkeypatch.setattr("sandbox.command_runner.os.kill", lambda pid, sig: kill_calls.append(("kill", pid, sig)))
    kill_process_tree(0)
    kill_process_tree(-1)
    assert kill_calls == []

    # _drain_and_capture_stream exact boundary vs truncation
    holder_exact: dict = {}
    _drain_and_capture_stream(io.BytesIO(b"12345"), 5, holder_exact)
    assert holder_exact == {"data": b"12345", "truncated": False}

    holder_trunc: dict = {}
    _drain_and_capture_stream(io.BytesIO(b"123456"), 5, holder_trunc)
    assert holder_trunc == {"data": b"12345", "truncated": True}

    # Multi-chunk truncation after buffer is already full
    class ChunkPipe:
        def __init__(self):
            self.chunks = [b"12345", b"67890", b""]
            self.closed = False

        def read(self, n: int):
            return self.chunks.pop(0)

        def close(self):
            self.closed = True

    cp = ChunkPipe()
    holder_multi: dict = {}
    _drain_and_capture_stream(cp, 5, holder_multi)
    assert holder_multi == {"data": b"12345", "truncated": True}
    assert cp.closed is True

    # WorkspaceCommandRunner validation & backend property
    runner = WorkspaceCommandRunner()
    assert runner.backend is None
    sentinel = object()
    runner.backend = sentinel  # type: ignore[assignment]
    assert runner.backend is sentinel

    for bad_cmd, bad_args in (
        ("", []),
        ("   ", []),
        ("pytest\x00", []),
        ("/usr/bin/pytest", []),
        ("bin\\pytest", []),
        ("curl", ["https://evil.com"]),
        ("pytest", ["-k", "a; rm -rf /"]),
        ("git", ["push", "origin", "main"]),
        ("git", ["fetch"]),
        ("git", ["pull"]),
        ("git", ["clone", "https://example.com/repo.git"]),
    ):
        with pytest.raises(WorkspacePolicyViolationError):
            runner.validate_command(bad_cmd, bad_args)

    # Valid command passes
    runner.validate_command("pytest", ["-q", "tests/test_app.py"])


# ---------------------------------------------------------------------------
# 6. ai.workflows.autonomous_task_workflow helpers & Redis state persistence
# ---------------------------------------------------------------------------


def test_autonomous_workflow_durability_and_redis_state(monkeypatch):
    from ai.workflows import autonomous_task_workflow as wf_mod
    from ai.workflows.workflow_models import AutonomousWorkflowResult, AutonomousWorkflowStatus

    # Durability mode detection
    monkeypatch.setattr(wf_mod, "HAS_DBOS", False)
    assert wf_mod._detect_durability_mode() == "NATIVE_TRANSIENT"

    # dbos_workflow & dbos_step native passthrough
    @wf_mod.dbos_workflow()
    def sample_wf(x: int) -> int:
        return x + 1

    @wf_mod.dbos_step()
    def sample_step(x: int) -> int:
        return x * 2

    assert sample_wf(3) == 4
    assert sample_step(5) == 10

    # Redis persistence with setex and set fallbacks + load from str/bytes/None/invalid
    res = AutonomousWorkflowResult(
        workflow_id="wf-1",
        task_id="task-1",
        status=AutonomousWorkflowStatus.RUNNING,
        durability_mode="NATIVE_TRANSIENT",
    )

    store_setex: dict[str, tuple[int, str]] = {}

    class RedisSetex:
        def setex(self, k: str, ttl: int, val: str):
            store_setex[k] = (ttl, val)

        def get(self, k: str):
            entry = store_setex.get(k)
            return entry[1].encode("utf-8") if entry else None

    monkeypatch.setattr(wf_mod, "get_redis", lambda: RedisSetex())
    wf_mod._persist_workflow_state_to_redis(res)
    loaded_bytes = wf_mod._load_workflow_state_from_redis("task_workflow:state:task-1")
    assert loaded_bytes is not None and loaded_bytes.workflow_id == "wf-1"
    assert wf_mod._load_workflow_state_from_redis("task_workflow:state:missing") is None

    store_set: dict[str, str] = {}

    class RedisSetOnly:
        def set(self, k: str, val: str, ex: int | None = None):
            store_set[k] = val

        def get(self, k: str):
            return store_set.get(k)

    monkeypatch.setattr(wf_mod, "get_redis", lambda: RedisSetOnly())
    wf_mod._persist_workflow_state_to_redis(res)
    loaded_str = wf_mod._load_workflow_state_from_redis("task_workflow:by_id:wf-1")
    assert loaded_str is not None and loaded_str.task_id == "task-1"

    monkeypatch.setattr(wf_mod, "get_redis", lambda: None)
    assert wf_mod._load_workflow_state_from_redis("task_workflow:by_id:wf-1") is None

