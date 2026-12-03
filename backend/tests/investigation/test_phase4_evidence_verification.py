"""Phase 4 tests: HypothesisEngine (T10), VerificationEngine (V-01..V-12, T27), Priority & Evidence API."""

from __future__ import annotations

from types import SimpleNamespace
import uuid

import pytest

from ai.llm.schemas import LLMResponse
from app.core.config import get_settings
from app.models.code_chunk import CodeChunk
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.models.user import UserRole
from app.repositories.investigation_repository import InvestigationRepository
from app.services.bug_priority_service import BugPriorityService
from app.services.investigation.llm_policy import LLMBudgetGuard
from app.services.investigation.models import StageStatus
from app.services.investigation.stages.hypotheses import HypothesisEngine
from app.services.investigation.stages.verification import (
    InvariantViolation,
    VerificationEngine,
    compute_logit_confidence,
)
from scanner.rule_registry import RuleRegistry


def _ev(kind: str, polarity: str = "SUPPORTS", *, decisive: bool = False, deterministic: bool = True,
        producer: str = "rule", weight: float = 0.0, payload: dict | None = None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        kind=kind,
        polarity=polarity,
        decisive=decisive,
        deterministic=deterministic,
        producer=producer,
        weight=weight,
        payload=payload or {},
    )


def test_t27_verified_and_reproduced_invariants_raise():
    """T27: Attempting VERIFIED/REPRODUCED without deterministic runner proof raises InvariantViolation."""
    ver = VerificationEngine()
    hyp = SimpleNamespace(state="SUPPORTED", category="security", evidence_hash="h1")

    with pytest.raises(InvariantViolation):
        ver.apply(hyp, [_ev("STATIC_RULE_MATCH")], requested_target="VERIFIED")

    with pytest.raises(InvariantViolation):
        ver.apply(hyp, [_ev("STATIC_RULE_MATCH")], requested_target="REPRODUCED")

    # Succeeds only with runner deterministic DIFFERENTIAL evidence
    ver.assert_target_state_invariant(
        "VERIFIED",
        [_ev("DIFFERENTIAL", "SUPPORTS", deterministic=True, producer="runner")],
    )


def test_verification_engine_rules_v01_to_v12_and_logit_confidence():
    ver = VerificationEngine()

    # V-01 DETECTED -> INVESTIGATING
    h = SimpleNamespace(state="DETECTED", category="security", evidence_hash="eh1")
    t1 = ver.apply(h, [], begin_investigation=True)
    assert t1 is not None and t1.to_state == "INVESTIGATING" and t1.rule_id == "V-01"

    # V-02 ALL_PATHS guard -> REFUTED
    h.state = "INVESTIGATING"
    t2 = ver.apply(
        h,
        [
            _ev("STATIC_RULE_MATCH", "SUPPORTS", payload={"precision_tier": "HIGH"}),
            _ev("GUARD", "CONTRADICTS", decisive=True, deterministic=True, payload={"dominance": "ALL_PATHS"}),
        ],
    )
    assert t2 is not None and t2.to_state == "REFUTED" and t2.rule_id == "V-02"

    # V-03 no deterministic support + MISSING_CONTEXT -> NEEDS_CONTEXT
    t3 = ver.apply(h, [_ev("MISSING_CONTEXT", "NEUTRAL", deterministic=True)])
    assert t3 is not None and t3.to_state == "NEEDS_CONTEXT" and t3.rule_id == "V-03"

    # V-04 HIGH static + EXECUTION_PATH entry point -> SUPPORTED
    evs_v4 = [
        _ev("STATIC_RULE_MATCH", "SUPPORTS", payload={"precision_tier": "HIGH"}),
        _ev("EXECUTION_PATH", "SUPPORTS", payload={"entry_point": {"route": "/x"}, "completeness": 1.0}),
    ]
    t4 = ver.apply(h, evs_v4)
    assert t4 is not None and t4.to_state == "SUPPORTED" and t4.rule_id == "V-04"
    assert compute_logit_confidence("HIGH", evs_v4) > 0.85

    # V-05 pattern only without reachability -> DETECTED
    t5 = ver.apply(h, [_ev("STATIC_RULE_MATCH", "SUPPORTS", payload={"precision_tier": "LOW"})])
    assert t5 is not None and t5.to_state == "DETECTED" and t5.rule_id == "V-05"

    # V-10 budget exhausted -> INCONCLUSIVE
    h.state = "INVESTIGATING"
    t10 = ver.apply(h, [], budget_exhausted=True)
    assert t10 is not None and t10.to_state == "INCONCLUSIVE" and t10.rule_id == "V-10"

    # V-11 human false-positive -> REFUTED (actor=user)
    h.state = "SUPPORTED"
    t11 = ver.apply(h, [_ev("HUMAN_FEEDBACK", "CONTRADICTS", payload={"verdict": "FALSE_POSITIVE"})])
    assert t11 is not None and t11.to_state == "REFUTED" and t11.rule_id == "V-11" and t11.actor == "user"

    # V-12 changed evidence_hash reopens REFUTED -> DETECTED
    h.state = "REFUTED"
    h.evidence_hash = "eh2"
    t12 = ver.apply(h, [], prior_refuted=SimpleNamespace(evidence_hash="eh1"))
    assert t12 is not None and t12.to_state == "DETECTED" and t12.rule_id == "V-12"


def test_priority_from_evidence_tests_never_lower_exploitability():
    """B5: Existing tests must NOT change E, while entry-point EXECUTION_PATH raises R to 90."""
    svc = BugPriorityService()
    base_evs = [
        _ev("TAINT_FLOW", "SUPPORTS"),
        _ev("EXECUTION_PATH", "SUPPORTS", payload={"entry_point": {"route": "/api/pay"}}),
    ]
    with_test_evs = [*base_evs, _ev("EXISTING_TEST", "NEUTRAL")]

    p1 = svc.calculate_from_evidence(severity="HIGH", category="security", confidence_score=0.8, evidence_items=base_evs)
    p2 = svc.calculate_from_evidence(severity="HIGH", category="security", confidence_score=0.8, evidence_items=with_test_evs)
    assert p1.reachability_score == 90.0
    assert p1.exploitability_score == 90.0
    assert p2.exploitability_score == p1.exploitability_score  # tests never lower E

    dead_p = svc.calculate_from_evidence(
        severity="HIGH",
        category="security",
        confidence_score=0.8,
        evidence_items=[_ev("DEAD_CODE", "CONTRADICTS")],
    )
    assert dead_p.reachability_score == 30.0
    assert RuleRegistry.get_instance().get_rule_profile("TAINT-SQL-001")["oracle_kind"] == "SINK_CAPTURE"


@pytest.mark.asyncio
async def test_t10_llm_hypothesis_wrong_quoted_code_discarded(tmp_path):
    """T10: HypothesisEngine drops LLM hypotheses whose quoted_code mismatches cited lines."""
    from tests.investigation.test_phase3_investigations import _make_isolated_session_factory, _seed_user_and_repo

    engine, factory = _make_isolated_session_factory(tmp_path)
    try:
        with factory() as s:
            user, repo = _seed_user_and_repo(s)
            rf = RepositoryFile(
                id=uuid.uuid4(),
                repository_id=repo.id,
                path="app/logic.py",
                language="python",
                size_bytes=80,
                line_count=4,
                content_hash="lh1",
            )
            s.add(rf)
            s.flush()
            s.add(
                CodeChunk(
                    id=uuid.uuid4(),
                    repository_id=repo.id,
                    file_id=rf.id,
                    token_count=10,
                    embedding=[0.0] * 768,
                    start_line=1,
                    end_line=3,
                    content="def calc(x):\n    return x / 2\n",
                    content_hash="lc1",
                )
            )
            inv_repo = InvestigationRepository(s)
            inv, _ = inv_repo.create_or_get_existing(
                repository_id=repo.id,
                user_id=user.id,
                mode="hybrid",
                scope={"kind": "repository"},
                base_revision=None,
                head_revision="rev1",
                policy={"mode": "hybrid", "llm_enabled": True, "token_budget": 10_000},
            )
            inv_repo.upsert_hypothesis_from_finding(
                investigation_id=inv.id,
                repository_id=repo.id,
                raw={
                    "rule_id": "LOGIC-1",
                    "category": "logic_error",
                    "severity": "MEDIUM",
                    "title": "Suspicious division",
                    "file_path": "app/logic.py",
                    "start_line": 2,
                    "end_line": 2,
                },
            )
            inv_id, repo_id = inv.id, repo.id

        class _BadQuoteGW:
            provider = SimpleNamespace(provider_name="groq")

            async def generate(self, req):
                return LLMResponse(
                    content=(
                        '{"hypotheses":[{"claim":"Null deref bug","category":"null_safety",'
                        '"file_path":"app/logic.py","start_line":2,"end_line":2,'
                        '"quoted_code":"nonexistent_variable.attr","trigger_conditions":["x=None"],'
                        '"oracle":{"kind":"EXCEPTION","exception_types":["AttributeError"]},"counter_checks":[]}]}'
                    ),
                    model="openai/gpt-oss-120b",
                    provider="groq",
                    finish_reason="stop",
                    input_tokens=30,
                    output_tokens=30,
                )

        ctx = SimpleNamespace(
            investigation_id=inv_id,
            repository_id=repo_id,
            head_revision="rev1",
            session_factory=factory,
            policy=SimpleNamespace(llm_enabled=True, token_budget=10_000),
            checkpoint=SimpleNamespace(tokens_used=0, llm_calls=0),
            llm_call_records=[],
            scanner_notes=[],
        )
        res = await HypothesisEngine(LLMBudgetGuard(_BadQuoteGW())).run(ctx, ctx.policy)
        assert res.status == StageStatus.SUCCEEDED
        assert res.metrics["llm_rejected"] == 1
        assert res.metrics["llm_added"] == 0
    finally:
        engine.dispose()


def test_evidence_and_feedback_api_endpoints(client, db_session, test_user, monkeypatch):
    """GET hypothesis evidence/transitions and POST FALSE_POSITIVE feedback (V-11 -> REFUTED)."""
    from app.core.security import create_access_token

    monkeypatch.setenv("JWT_SECRET", "0123456789abcdef0123456789abcdef")
    get_settings.cache_clear()
    test_user.role = UserRole.DEVELOPER
    db_session.flush()

    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=test_user.id,
        installation_id="inst-ev",
        account_login=test_user.login,
        permissions={"contents": "read"},
    )
    db_session.add(inst)
    db_session.flush()
    repo = Repository(
        id=uuid.uuid4(),
        user_id=test_user.id,
        installation_id=inst.id,
        github_repo_id="repo-ev",
        owner=test_user.login,
        name="ev-repo",
        default_branch="main",
        active_commit_sha="rev-ev",
        sync_status=SyncStatus.SYNCED,
    )
    db_session.add(repo)
    db_session.flush()

    inv_repo = InvestigationRepository(db_session)
    inv, _ = inv_repo.create_or_get_existing(
        repository_id=repo.id,
        user_id=test_user.id,
        mode="offline",
        scope={"kind": "repository"},
        base_revision=None,
        head_revision="rev-ev",
        policy={"mode": "offline"},
    )
    hyp = inv_repo.upsert_hypothesis_from_finding(
        investigation_id=inv.id,
        repository_id=repo.id,
        raw={
            "rule_id": "TAINT-SQL-001",
            "category": "security",
            "severity": "HIGH",
            "title": "SQL injection",
            "file_path": "app/db.py",
            "start_line": 10,
            "end_line": 10,
        },
    )
    token, _ = create_access_token(user_id=str(test_user.id))
    headers = {"Authorization": f"Bearer {token}"}

    r_ev = client.get(f"/api/v1/bug-investigations/{inv.id}/hypotheses/{hyp.id}/evidence", headers=headers)
    assert r_ev.status_code == 200
    assert len(r_ev.json()["evidence"]) >= 1

    r_fb = client.post(
        f"/api/v1/bug-investigations/{inv.id}/hypotheses/{hyp.id}/feedback",
        json={"verdict": "FALSE_POSITIVE", "comment": "Sanitized in caller"},
        headers=headers,
    )
    assert r_fb.status_code == 200
    assert r_fb.json()["state"] == "REFUTED"
    assert r_fb.json()["rule_id"] == "V-11"


@pytest.mark.asyncio
async def test_evidence_collector_and_verify_static_stage_end_to_end(tmp_path):
    """EvidenceCollector + run_verify_static_stage refutes ALL_PATHS guarded code (V-02)."""
    from app.services.investigation.stages.evidence import EvidenceCollector
    from app.services.investigation.stages.verification import run_verify_static_stage
    from tests.investigation.test_phase3_investigations import _make_isolated_session_factory, _seed_user_and_repo

    engine, factory = _make_isolated_session_factory(tmp_path)
    try:
        with factory() as s:
            user, repo = _seed_user_and_repo(s)
            rf = RepositoryFile(
                id=uuid.uuid4(),
                repository_id=repo.id,
                path="app/guarded.py",
                language="python",
                size_bytes=100,
                line_count=6,
                content_hash="gh1",
            )
            s.add(rf)
            s.flush()
            s.add(
                CodeChunk(
                    id=uuid.uuid4(),
                    repository_id=repo.id,
                    file_id=rf.id,
                    token_count=15,
                    embedding=[0.0] * 768,
                    start_line=1,
                    end_line=5,
                    content="def f(user):\n    if user is None:\n        return None\n    return user.name\n",
                    content_hash="gc1",
                )
            )
            inv_repo = InvestigationRepository(s)
            inv, _ = inv_repo.create_or_get_existing(
                repository_id=repo.id,
                user_id=user.id,
                mode="offline",
                scope={"kind": "repository"},
                base_revision=None,
                head_revision="rev-g",
                policy={"mode": "offline", "max_hypotheses": 10, "max_depth": 2},
            )
            hyp = inv_repo.upsert_hypothesis_from_finding(
                investigation_id=inv.id,
                repository_id=repo.id,
                raw={
                    "rule_id": "NULL-DEREF-001",
                    "category": "null_safety",
                    "severity": "HIGH",
                    "title": "Possible None deref",
                    "file_path": "app/guarded.py",
                    "start_line": 4,
                    "end_line": 4,
                },
            )
            inv_id, repo_id, hyp_id = inv.id, repo.id, hyp.id

        ctx = SimpleNamespace(
            investigation_id=inv_id,
            repository_id=repo_id,
            head_revision="rev-g",
            session_factory=factory,
            raw_candidates=[],
            policy=SimpleNamespace(max_hypotheses=10, max_depth=2),
        )
        ev_res = await EvidenceCollector().run(ctx, ctx.policy)
        assert ev_res.metrics["guards_found"] == 1

        ver_res = await run_verify_static_stage(ctx, ctx.policy)
        assert ver_res.metrics["refuted"] == 1

        with factory() as s:
            updated = InvestigationRepository(s).load_hypothesis(inv_id, hyp_id)
            trs = InvestigationRepository(s).list_transitions(hyp_id)
            assert updated is not None and updated.state == "REFUTED"
            assert updated.priority_score is not None
            assert [t.rule_id for t in trs] == ["V-01", "V-02"]
    finally:
        engine.dispose()
