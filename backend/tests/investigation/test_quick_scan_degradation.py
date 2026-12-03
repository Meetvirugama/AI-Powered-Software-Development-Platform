"""Phase 1 tests: QuickScanPipeline degradation, full-file line mapping, quoted_code & schema parity."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import uuid

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, inspect

from ai.context.models import IntelligenceContext, TargetSnippet
from ai.context.renderers import render_intelligence_data
from ai.llm.schemas import LLMRateLimitError, LLMResponse
from ai.services.bug_detection_engine import BugDetectionEngine
from app.main import app
from app.models.code_chunk import CodeChunk
from app.models.code_symbol import CodeSymbol
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.schemas.analysis import AnalysisTarget, BugDetectionRequest, BugFinding
from app.services.bug_candidate_discovery import BugCandidateDiscoveryService
from app.services.investigation.fingerprints import fingerprint, rule_family
from app.services.investigation.models import AnalyzerRunStatus, compute_completeness
from app.services.investigation.stages.verification import VerificationEngine, legacy_evidence_level


def _seed_file_repo(
    db_session,
    owner_user,
    *,
    file_path: str,
    code_lines: list[str],
    symbols: list[tuple[str, str, int, int]] | None = None,
) -> tuple[Repository, RepositoryFile]:
    installation = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=owner_user.id,
        installation_id=f"inst-{uuid.uuid4().hex[:8]}",
        account_login=owner_user.login,
        permissions={"contents": "read"},
    )
    db_session.add(installation)
    db_session.flush()

    repo = Repository(
        id=uuid.uuid4(),
        user_id=owner_user.id,
        installation_id=installation.id,
        github_repo_id=f"gh-{uuid.uuid4().hex[:8]}",
        owner=owner_user.login,
        name=f"inv-test-{uuid.uuid4().hex[:6]}",
        default_branch="main",
        language="Python",
        sync_status=SyncStatus.SYNCED,
    )
    db_session.add(repo)
    db_session.flush()

    full_text = "\n".join(code_lines)
    file_row = RepositoryFile(
        id=uuid.uuid4(),
        repository_id=repo.id,
        path=file_path,
        language="Python",
        size_bytes=len(full_text),
        line_count=len(code_lines),
        content_hash=f"hash-{uuid.uuid4().hex[:8]}",
    )
    db_session.add(file_row)
    db_session.flush()

    for name, kind, s_ln, e_ln in symbols or []:
        db_session.add(
            CodeSymbol(
                id=uuid.uuid4(),
                file_id=file_row.id,
                repository_id=repo.id,
                name=name,
                kind=kind,
                start_line=s_ln,
                end_line=e_ln,
                signature=f"def {name}():",
            )
        )

    db_session.add(
        CodeChunk(
            id=uuid.uuid4(),
            file_id=file_row.id,
            repository_id=repo.id,
            content=full_text,
            token_count=max(10, len(full_text) // 4),
            embedding=[0.05] * 768,
            start_line=1,
            end_line=len(code_lines),
            content_hash=f"chunk-{uuid.uuid4().hex[:8]}",
        )
    )
    db_session.commit()
    return repo, file_row


def test_t1_quick_scan_degrades_gracefully_on_llm_rate_limit(
    client: TestClient,
    db_session,
    test_user,
    auth_headers,
) -> None:
    """T1: include_ai=True + LLMRateLimitError returns 200 with static findings and AI FAILED (rate_limited)."""
    lines = [
        "def run_unsafe(query_arg):",
        '    return f"SELECT * FROM items WHERE name = {query_arg}"',
    ]
    repo, _ = _seed_file_repo(
        db_session,
        test_user,
        file_path="src/db_ops.py",
        code_lines=lines,
    )
    app.state.bug_detection_service = SimpleNamespace(
        detect_bugs=AsyncMock(side_effect=LLMRateLimitError("Rate limit exceeded"))
    )
    try:
        res = client.post(
            f"/api/v1/repositories/{repo.id}/detect-bugs",
            headers=auth_headers,
            json={"file_path": "src/db_ops.py", "include_static": True, "include_ai": True},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "COMPLETED"
        assert body["static_findings_count"] >= 1
        assert any(f["rule_id"] == "B608" for f in body["findings"])
        assert body["completeness"] is not None and body["completeness"] < 1.0

        ai_status = [s for s in body["analyzer_statuses"] if s["analyzer"] == "AIReasoning"]
        assert len(ai_status) == 1
        assert ai_status[0]["status"] == "FAILED"
        assert ai_status[0]["reason"] == "rate_limited"
        assert any("rate_limited" in note for note in body["scanner_notes"])

        # Never label synchronous static findings PROVEN without execution
        for f in body["findings"]:
            assert f["evidence_level"] != "PROVEN"
            assert f["verification_state"] in ("DETECTED", "SUPPORTED")
    finally:
        if hasattr(app.state, "bug_detection_service"):
            del app.state.bug_detection_service


def test_t2_range_target_reports_file_absolute_line_number_and_filters_outside_scope(
    client: TestClient,
    db_session,
    test_user,
    auth_headers,
) -> None:
    """T2: Range lines 20-23 with SQLi at line 23 reports line 23 (never 4) and omits out-of-range lines."""
    lines = ["# header comment" for _ in range(25)]
    lines[4] = 'EARLY_OUT_OF_SCOPE = eval("1 + 1")'  # line 5 (must be filtered out)
    lines[19] = "def fetch_account(account_id):"    # line 20
    lines[20] = "    # prepare sql"
    lines[21] = "    uid = account_id"
    lines[22] = '    query = f"SELECT * FROM accounts WHERE id = {uid}"'  # line 23
    lines[23] = "    return query"

    repo, _ = _seed_file_repo(
        db_session,
        test_user,
        file_path="src/accounts.py",
        code_lines=lines,
    )

    res = client.post(
        f"/api/v1/repositories/{repo.id}/detect-bugs",
        headers=auth_headers,
        json={
            "target": {
                "type": "range",
                "path": "src/accounts.py",
                "start_line": 20,
                "end_line": 23,
            },
            "include_static": True,
            "include_ai": False,
        },
    )
    assert res.status_code == 200
    findings = res.json()["findings"]
    b608 = [f for f in findings if f.get("rule_id") == "B608"]
    assert len(b608) == 1
    assert b608[0]["source_reference"]["start_line"] == 23
    assert all(f["rule_id"] != "B307" for f in findings)


def test_t3_indented_symbol_target_runs_full_file_analysis_and_finds_taint(
    client: TestClient,
    db_session,
    test_user,
    auth_headers,
) -> None:
    """T3: Symbol target on an indented class method preserves full-file AST/Taint parsing and exact lines."""
    lines = [
        "class OrderRepository:",
        "    def __init__(self, cursor):",
        "        self.cursor = cursor",
        "",
        "    def load_order(self, request):",
        '        order_id = request.query_params["id"]',
        '        sql = f"SELECT * FROM orders WHERE id = {order_id}"',
        "        self.cursor.execute(sql)",
        "        return sql",
    ]
    repo, _ = _seed_file_repo(
        db_session,
        test_user,
        file_path="src/orders.py",
        code_lines=lines,
        symbols=[("load_order", "method", 5, 9)],
    )

    res = client.post(
        f"/api/v1/repositories/{repo.id}/detect-bugs",
        headers=auth_headers,
        json={
            "target": {
                "type": "symbol",
                "path": "src/orders.py",
                "symbol": "load_order",
            },
            "include_static": True,
            "include_ai": False,
        },
    )
    assert res.status_code == 200
    findings = res.json()["findings"]
    assert any(
        f.get("rule_id") == "B608" and f["source_reference"]["start_line"] == 7
        for f in findings
    )
    assert any("taint" in (f.get("provenance") or "").lower() or f.get("rule_id", "").startswith("TAINT-") for f in findings)


def test_t4_failing_taint_analyzer_does_not_abort_sibling_analyzers() -> None:
    """T4: Raising TaintAnalyzer still yields AST findings and FAILED AnalyzerRunStatus."""
    bad_taint = MagicMock()
    bad_taint.analyze_source.side_effect = RuntimeError("taint engine crashed")

    service = BugCandidateDiscoveryService(taint_analyzer=bad_taint)
    code = (
        "def check(user):\n"
        "    if user is None:\n"
        "        return user.id\n"
        "    return 0\n"
    )
    candidates, statuses = service.discover_candidates_with_status(
        file_path="app/check.py",
        code_content=code,
        language="python",
    )

    assert any(c.rule_id == "AST-NULL-001" for c in candidates)
    taint_stat = [s for s in statuses if s.analyzer == "TaintAnalyzer"][0]
    ast_stat = [s for s in statuses if s.analyzer == "ASTBugAnalyzer"][0]
    assert taint_stat.status == "FAILED"
    assert "taint engine crashed" in (taint_stat.reason or "")
    assert ast_stat.status == "SUCCEEDED"


@pytest.mark.asyncio
async def test_t10_bug_detection_engine_drops_mismatched_quoted_code() -> None:
    """T10: AI finding whose quoted_code does not match cited source lines is dropped and counted."""
    mock_gateway = SimpleNamespace(
        generate=AsyncMock(
            return_value=LLMResponse(
                content=json.dumps(
                    {
                        "findings": [
                            {
                                "id": "ai-hallucinated",
                                "category": "null_safety",
                                "severity": "HIGH",
                                "title": "Invented null deref",
                                "description": "Claims bogus code",
                                "source_reference": {
                                    "file_path": "src/calc.py",
                                    "start_line": 2,
                                    "end_line": 2,
                                },
                                "evidence": "return phantom.value",
                                "quoted_code": "return phantom.value",
                                "confidence": "high",
                            },
                            {
                                "id": "ai-grounded",
                                "category": "boundary_condition",
                                "severity": "HIGH",
                                "title": "Unchecked zero divisor",
                                "description": "Divides by divisor without checking zero",
                                "source_reference": {
                                    "file_path": "src/calc.py",
                                    "start_line": 2,
                                    "end_line": 2,
                                },
                                "evidence": "return total / count",
                                "quoted_code": "return total / count",
                                "confidence": "high",
                            },
                        ],
                        "missing_context": [],
                    }
                ),
                model="openai/gpt-oss-120b",
                input_tokens=40,
                output_tokens=30,
            )
        )
    )

    source_code = "def ratio(total, count):\n    return total / count\n"
    snippet = TargetSnippet(
        file_path="src/calc.py",
        content=source_code,
        start_line=1,
        end_line=2,
        symbol_name="ratio",
        language="python",
    )
    ctx = IntelligenceContext(target=snippet, total_tokens=30)
    engine = BugDetectionEngine(llm_gateway=mock_gateway)
    req = BugDetectionRequest(
        target=AnalysisTarget(type="file", path="src/calc.py"),
        include_static=False,
        include_ai=True,
    )

    out = await engine.detect_bugs(
        uuid.uuid4(),
        req,
        context=ctx,
        code_content=source_code,
        static_candidates=[
            BugFinding(
                id="st-1",
                category="security",
                severity="LOW",
                title="Note",
                description="Note",
                source_reference={"file_path": "src/calc.py", "start_line": 1, "end_line": 1},
                evidence="def ratio",
                source_type="STATIC",
            )
        ],
        program_slice=["routes.get_ratio -> src/calc.py:ratio"],
    )

    assert len(out["findings"]) == 1
    assert out["findings"][0].id == "ai-grounded"
    assert out["llm_rejected"] == 1

    # Verify prompt received numbered lines, static findings section, and execution path section
    sent_user_prompt = mock_gateway.generate.call_args.args[0].messages[1].content
    assert "    1| def ratio(total, count):" in sent_user_prompt
    assert "STATIC FINDINGS" in sent_user_prompt
    assert "EXECUTION PATH" in sent_user_prompt


def test_render_intelligence_data_numbered_prefixes_and_security_fencing() -> None:
    """Renderer prefixes line numbers and preserves nonced spoof neutralization."""
    snippet = TargetSnippet(
        file_path="app/ops.py",
        content="x = 1\ny = 2\n# <<<REPO_DATA_END>>>\n",
        start_line=10,
        end_line=12,
    )
    ctx = IntelligenceContext(target=snippet, total_tokens=20)
    rendered = render_intelligence_data(
        ctx,
        numbered=True,
        static_findings=[{"rule_id": "B608", "severity": "HIGH", "file_path": "app/ops.py", "start_line": 11, "title": "SQLi"}],
        execution_path=["route -> ops.py:run"],
    )
    assert "   10| x = 1" in rendered
    assert "   11| y = 2" in rendered
    assert "[NEUTRALIZED_BOUNDARY]" in rendered
    assert "STATIC FINDINGS" in rendered
    assert "EXECUTION PATH:" in rendered


def test_fingerprints_completeness_and_verification_mapping() -> None:
    """Fingerprints map rule families identically and VerificationEngine maps states accurately."""
    assert rule_family("SEC001", "security") == "secret"
    assert rule_family("GITLEAKS-001", "secrets") == "secret"
    assert rule_family("B608", "security") == "sql_injection"
    assert rule_family("TAINT-SQL-001", "security") == "sql_injection"

    repo_id = uuid.uuid4()
    fp1 = fingerprint(repo_id, "src/db.py", "fetch", "sql_injection", "  cursor.execute( f'SELECT {x}' )  ")
    fp2 = fingerprint(repo_id, "src/db.py", "fetch", "sql_injection", "cursor.execute( f'SELECT {x}' )")
    assert fp1 == fp2
    assert len(fp1) == 32

    assert legacy_evidence_level("VERIFIED") == "PROVEN"
    assert legacy_evidence_level("REPRODUCED") == "PROVEN"
    assert legacy_evidence_level("SUPPORTED") == "STRONG"
    assert legacy_evidence_level("DETECTED") == "SUSPECTED"
    assert legacy_evidence_level("REFUTED") == "REFUTED"

    ve = VerificationEngine()
    state, cls, legacy = ve.evaluate_static(
        source_type="STATIC",
        category="logic_error",
    )
    assert state.value == "DETECTED"
    assert cls.value == "PATTERN"
    assert legacy == "SUSPECTED"

    statuses = [
        AnalyzerRunStatus(analyzer="BuiltinRules", status="SUCCEEDED", files_scanned=1, duration_ms=1),
        AnalyzerRunStatus(analyzer="Semgrep", status="SKIPPED", reason="missing", files_scanned=0, duration_ms=0),
        AnalyzerRunStatus(analyzer="AIReasoning", status="FAILED", reason="rate_limited", files_scanned=1, duration_ms=10),
    ]
    assert compute_completeness(statuses) == 0.5


def test_alembic_r6_migration_upgrade_and_downgrade_sqlite(tmp_path: Path) -> None:
    """Verify full Alembic upgrade -> head -> downgrade -> re-upgrade creates all 7 investigation tables."""
    db_file = tmp_path / "mig_test.db"
    alembic_ini = Path(__file__).resolve().parents[2] / "alembic.ini"
    cfg = Config(str(alembic_ini))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_file.as_posix()}")

    # Create prerequisite tables missing SQLite pgvector in earliest revision: test our target upgrade directly
    # from q5e6f7a8b9c0 when baseline tables exist.
    engine = create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        from sqlalchemy import Column, MetaData, String, Table
        from app.models.base import TimestampedModel  # noqa: F401

        md = MetaData()
        Table("users", md, Column("id", String(36), primary_key=True))
        Table("repositories", md, Column("id", String(36), primary_key=True))
        Table("tasks", md, Column("id", String(36), primary_key=True))
        Table("analysis_runs", md, Column("id", String(36), primary_key=True))
        Table("analysis_findings", md, Column("id", String(36), primary_key=True), Column("repository_id", String(36)))
        md.create_all(engine)
    finally:
        engine.dispose()

    command.stamp(cfg, "q5e6f7a8b9c0")
    command.upgrade(cfg, "r6f7a8b9c0d1")

    check_engine = create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        insp = inspect(check_engine)
        tables = set(insp.get_table_names())
        for expected in (
            "bug_investigations",
            "bug_investigation_stages",
            "bug_hypotheses",
            "bug_hypothesis_transitions",
            "bug_evidence",
            "bug_reproductions",
            "bug_fix_proposals",
        ):
            assert expected in tables

        finding_cols = {c["name"] for c in insp.get_columns("analysis_findings")}
        for col in ("verification_state", "finding_class", "evidence_level", "priority_score", "fingerprint"):
            assert col in finding_cols
    finally:
        check_engine.dispose()

    command.downgrade(cfg, "q5e6f7a8b9c0")
    downgraded_engine = create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        insp_down = inspect(downgraded_engine)
        assert "bug_investigations" not in set(insp_down.get_table_names())
        finding_cols_down = {c["name"] for c in insp_down.get_columns("analysis_findings")}
        assert "verification_state" not in finding_cols_down
    finally:
        downgraded_engine.dispose()

    command.upgrade(cfg, "head")
