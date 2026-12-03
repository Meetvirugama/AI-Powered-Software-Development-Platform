"""Phase 0 honesty & cleanup regression tests for the Bug Detection pipeline."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from ai.prompts import get_prompt_metadata
from ai.services.bug_detection_engine import BugDetectionEngine
from app.main import app
from app.models.code_chunk import CodeChunk
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.models.user import User
from app.repositories.analysis_run_repository import AnalysisRunRepository
from app.schemas.analysis import AnalysisSourceReference, AnalysisTarget, BugDetectionRequest, BugFinding
from app.services.analysis_run_history_service import AnalysisRunHistoryService
from app.services.bug_candidate_discovery import BugCandidateDiscoveryService
from app.services.bug_detection_orchestrator import filter_and_rank_findings
from app.services.bug_validation_service import BugValidationService
from app.services.explanation_orchestrator import PersistenceOutcome, record_analysis_run
from scanner.ast_rules import ASTBugAnalyzer


def _seed_repo(db_session: Session, user: User, *, path: str, code: str, language: str = "Python") -> Repository:
    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id=f"inst-{uuid.uuid4().hex[:8]}",
        account_login=user.login,
        permissions={"contents": "read"},
    )
    db_session.add(inst)
    db_session.flush()

    repo = Repository(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id=inst.id,
        github_repo_id=f"gh-{uuid.uuid4().hex[:8]}",
        owner=user.login,
        name="phase0-bug-repo",
        default_branch="main",
        language=language,
        sync_status=SyncStatus.SYNCED,
    )
    db_session.add(repo)
    db_session.flush()

    f_row = RepositoryFile(
        id=uuid.uuid4(),
        repository_id=repo.id,
        path=path,
        language=language,
        size_bytes=len(code.encode("utf-8")),
        line_count=max(1, len(code.splitlines())),
        content_hash=uuid.uuid4().hex,
    )
    db_session.add(f_row)
    db_session.flush()

    db_session.add(
        CodeChunk(
            id=uuid.uuid4(),
            repository_id=repo.id,
            file_id=f_row.id,
            content=code,
            token_count=max(1, len(code.split())),
            embedding=[0.0] * 768,
            start_line=1,
            end_line=max(1, len(code.splitlines())),
            content_hash=uuid.uuid4().hex,
            chunk_metadata={"file_path": path},
        )
    )
    db_session.commit()
    return repo


@pytest.mark.asyncio
async def test_bug_detection_engine_drops_findings_without_evidence() -> None:
    """Phase 0: Never fabricate 'Identified during AST and pattern inspection.' when evidence is missing."""
    payload = {
        "findings": [
            {
                "id": "no-ev",
                "category": "null_safety",
                "severity": "HIGH",
                "title": "Missing evidence finding",
                "description": "Model omitted evidence.",
                "source_reference": {"file_path": "app.py", "start_line": 2, "end_line": 2},
            },
            {
                "id": "with-ev",
                "category": "off_by_one",
                "severity": "MEDIUM",
                "title": "Real loop bound defect",
                "description": "Loop iterates past end.",
                "source_reference": {"file_path": "app.py", "start_line": 4, "end_line": 5},
                "quoted_code": "for i in range(len(items) + 1):",
            },
        ],
        "missing_context": [],
    }
    gateway = MagicMock()
    gateway.provider = SimpleNamespace(provider_name="groq")
    gateway.generate = AsyncMock(
        return_value=SimpleNamespace(content=json.dumps(payload), model="openai/gpt-oss-120b")
    )

    engine = BugDetectionEngine(llm_gateway=gateway)
    req = BugDetectionRequest(target=AnalysisTarget(path="app.py"), include_static=False, include_ai=True)
    source = (
        "def f(items):\n"
        "    total = 0\n"
        "    # loop next\n"
        "    for i in range(len(items) + 1):\n"
        "        total += items[i]\n"
        "    return total\n"
    )
    res = await engine.detect_bugs(uuid.uuid4(), req, code_content=source)

    assert len(res["findings"]) == 1
    assert res["findings"][0].id == "with-ev"
    assert res["findings"][0].evidence == "for i in range(len(items) + 1):"
    assert "Identified during AST and pattern inspection." not in res["findings"][0].evidence


def test_associated_tests_do_not_lower_security_priority() -> None:
    """Phase 0 (T7 / D6): Having unit tests next to vulnerable code must not lower security priority."""
    val_svc = BugValidationService()
    fake_test = SimpleNamespace(test_file_path="tests/test_api.py", test_symbol_name="test_query")

    val_no_tests = val_svc.validate_candidate(
        title="SQL injection",
        category="security",
        evidence="cursor.execute(f'SELECT {x}')",
        source_type="TAINT",
        has_dependency_trace=True,
        associated_tests=[],
    )
    val_with_tests = val_svc.validate_candidate(
        title="SQL injection",
        category="security",
        evidence="cursor.execute(f'SELECT {x}')",
        source_type="TAINT",
        has_dependency_trace=True,
        associated_tests=[fake_test],
    )

    assert val_with_tests.counterevidence == []
    assert val_with_tests.evidence_level == val_no_tests.evidence_level == "STRONG"

    base_finding = BugFinding(
        id="sec-1",
        category="security",
        severity="HIGH",
        title="SQL injection",
        description="Unsanitized query",
        source_reference=AnalysisSourceReference(file_path="api.py", start_line=10, end_line=10),
        evidence="cursor.execute(q)",
        source_type="STATIC",
        dependency_trace=["api.py:10"],
        evidence_level=val_with_tests.evidence_level,
        counterevidence=val_with_tests.counterevidence,
    )
    ranked_with_tests = filter_and_rank_findings([base_finding])
    assert ranked_with_tests[0].evidence_level != "PROVEN"
    assert (ranked_with_tests[0].priority_score or 0) >= 70


def test_discovery_failure_isolated_and_reported_in_scanner_notes(
    client: TestClient,
    db_session: Session,
    test_user: User,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 0 (T4 / D10): Sub-analyzer failure does not lose AST findings and surfaces in scanner_notes."""
    code = "def risky():\n    return eval('1+1')\n"
    repo = _seed_repo(db_session, test_user, path="src/risky.py", code=code)

    from scanner.taint_analyzer import TaintAnalyzer

    def _boom(*args, **kwargs):
        raise RuntimeError("taint engine exploded with secret ghp_1234567890abcdef1234567890abcdef1234")

    monkeypatch.setattr(TaintAnalyzer, "analyze_source", _boom)
    app.state.bug_detection_service = SimpleNamespace(detect_bugs=AsyncMock(return_value={"findings": []}))
    try:
        resp = client.post(
            f"/api/v1/repositories/{repo.id}/detect-bugs",
            headers=auth_headers,
            json={"file_path": "src/risky.py"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        # AST findings still returned despite TaintAnalyzer raising
        assert body["total_findings"] >= 1
        assert all(f["evidence_level"] != "PROVEN" for f in body["findings"])
        assert any("TaintAnalyzer failed" in n for n in body["scanner_notes"])
        assert "ghp_1234567890" not in " ".join(body["scanner_notes"])
    finally:
        if hasattr(app.state, "bug_detection_service"):
            del app.state.bug_detection_service


def test_detect_bugs_separates_refuted_findings_and_never_labels_proven(
    client: TestClient,
    db_session: Session,
    test_user: User,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 0 (T5 / D3 / D4): Refuted findings move to `refuted` and static hits never get PROVEN."""
    code = "def get_name(user):\n    if user is None:\n        return ''\n    return user.name\n"
    repo = _seed_repo(db_session, test_user, path="src/users.py", code=code)

    orig_val = BugValidationService.validate_candidate

    def _guarded_validate(self, **kwargs):
        # Simulate defensive guard extracted for null_safety candidate
        guards = list(kwargs.get("guards") or [])
        if kwargs.get("category") == "null_safety":
            guards.append("if user is None: return ''")
        kwargs["guards"] = guards
        return orig_val(self, **kwargs)

    monkeypatch.setattr(BugValidationService, "validate_candidate", _guarded_validate)

    ai_findings = [
        {
            "id": "ai-null-1",
            "category": "null_safety",
            "severity": "HIGH",
            "title": "Possible None dereference on user",
            "description": "user may be None.",
            "source_reference": {"file_path": "src/users.py", "start_line": 4, "end_line": 4},
            "evidence": "return user.name",
            "source_type": "AI",
        },
        {
            "id": "ai-logic-1",
            "category": "logic_error",
            "severity": "MEDIUM",
            "title": "Empty string fallback ambiguity",
            "description": "Empty string cannot be distinguished from empty name.",
            "source_reference": {"file_path": "src/users.py", "start_line": 3, "end_line": 3},
            "evidence": "return ''",
            "source_type": "AI",
        },
    ]
    app.state.bug_detection_service = SimpleNamespace(detect_bugs=AsyncMock(return_value={"findings": ai_findings}))
    try:
        resp = client.post(
            f"/api/v1/repositories/{repo.id}/detect-bugs",
            headers=auth_headers,
            json={"file_path": "src/users.py"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()

        assert all(f["category"] != "null_safety" for f in body["findings"])
        assert all(f["evidence_level"] != "PROVEN" for f in body["findings"])
        assert len(body["refuted"]) == 1
        assert body["refuted"][0]["category"] == "null_safety"
        assert body["refuted"][0]["evidence_level"] == "REFUTED"

        # Verify persisted run restores `refuted` on reopen
        repo_layer = AnalysisRunRepository(db_session)
        reopened = repo_layer.reopen_bug_scan(body["run_id"], repository_id=repo.id)
        assert reopened is not None
        assert len(reopened["refuted"]) == 1
        assert reopened["refuted"][0]["evidence_level"] == "REFUTED"
    finally:
        if hasattr(app.state, "bug_detection_service"):
            del app.state.bug_detection_service


def test_record_analysis_run_uses_bug_detection_prompt_id_and_returns_outcome(db_session: Session) -> None:
    """Phase 0 (B16): detect_bugs runs stamp bug_detection_system prompt version and return PersistenceOutcome."""
    payload: dict = {"status": "COMPLETED"}
    app_state = SimpleNamespace()
    run_id = str(uuid.uuid4())

    outcome = record_analysis_run(
        app_state,
        None,
        run_id=run_id,
        repository_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        feature_type="detect_bugs",
        status="COMPLETED",
        target=AnalysisTarget(path="src/app.py"),
        revision="abc123",
        result_payload=payload,
    )
    assert isinstance(outcome, PersistenceOutcome)
    assert outcome.persisted_to_db is False
    assert outcome.fell_back_to_memory is True
    stored_payload = app_state._analysis_run_history[run_id]["result_payload"]
    assert stored_payload["prompt_id"] == "bug_detection_system"
    assert stored_payload["prompt_version"] == get_prompt_metadata("bug_detection_system").version

    # Sibling AnalysisRunHistoryService.record_run uses the same mapping
    mock_session = MagicMock()
    svc = AnalysisRunHistoryService(session_factory=lambda: mock_session)
    rec = {
        "id": str(uuid.uuid4()),
        "repository_id": str(uuid.uuid4()),
        "user_id": str(uuid.uuid4()),
        "feature_type": "detect_bugs",
        "status": "COMPLETED",
        "result_payload": {"status": "COMPLETED"},
    }
    svc.record_run(rec, db=mock_session)
    assert rec["result_payload"]["prompt_version"] == get_prompt_metadata("bug_detection_system").version


def test_js_parser_ignores_template_literals_and_pins_real_syntax_error_line() -> None:
    """Modern JS template strings/regexes do not trigger whole-file AST-SYNTAX-ERROR; real errors pin exact line."""
    analyzer = ASTBugAnalyzer()
    valid_js = (
        "const msg = `hello {\n"
        "  // fake comment inside template\n"
        "  world ${user?.name || 'anon'}\n"
        "`;\n"
        "const pattern = /https:\\/\\/example\\.com\\/{id}/g;\n"
        "function greet(name) {\n"
        "  return `${msg} ${name}`;\n"
        "}\n"
    )
    ok_res = analyzer.analyze_code(valid_js, file_path="scripts/ai_service.js", language="JavaScript")
    assert not any(f.rule_id == "AST-SYNTAX-ERROR" for f in ok_res.findings)

    broken_js = (
        "function ok() {\n"
        "  return 1;\n"
        "}\n"
        "function broken() {\n"
        "  if (true) {\n"
        "    return 2;\n"
        "}\n"
    )
    bad_res = analyzer.analyze_code(broken_js, file_path="scripts/broken.js", language="JavaScript")
    syntax_findings = [f for f in bad_res.findings if f.rule_id == "AST-SYNTAX-ERROR"]
    assert len(syntax_findings) == 1
    sf = syntax_findings[0]
    assert sf.line_number in (4, 5, 7)
    assert sf.end_line == sf.line_number
    assert "File failed grammar verification" not in sf.evidence


def test_detect_bugs_surfaces_persistence_fallback_in_scanner_notes(
    client: TestClient,
    db_session: Session,
    test_user: User,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phase 0 (B16): DB persistence fallback surfaces clearly in scanner_notes."""
    repo = _seed_repo(db_session, test_user, path="src/clean.py", code="def ok(x):\n    return x + 1\n")

    from app.api.v1.analysis import bugs as bugs_mod

    def _fallback_record(*args, **kwargs):
        return PersistenceOutcome(persisted_to_db=False, fell_back_to_memory=True, error="db offline")

    monkeypatch.setattr(bugs_mod, "record_analysis_run", _fallback_record)
    app.state.bug_detection_service = SimpleNamespace(detect_bugs=AsyncMock(return_value={"findings": []}))
    try:
        resp = client.post(
            f"/api/v1/repositories/{repo.id}/detect-bugs",
            headers=auth_headers,
            json={"file_path": "src/clean.py"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert any("in-memory storage" in note for note in body["scanner_notes"])
    finally:
        if hasattr(app.state, "bug_detection_service"):
            del app.state.bug_detection_service
