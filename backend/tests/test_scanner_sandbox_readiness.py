"""Phase 9 regression tests for SYNC-015: Production Scanners, Sandbox Readiness & Startup."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import Settings
from app.core.database import Base
from app.main import app
from app.services.bug_candidate_discovery import BugCandidateDiscoveryService
from review.static_reviewer import StaticReviewer
from sandbox.exceptions import SandboxSecurityError
from sandbox.factory import SandboxFactory


REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_sqlite_session_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    for table in Base.metadata.tables.values():
        pg_indexes = [
            idx
            for idx in list(table.indexes)
            if any(
                "to_tsvector" in str(getattr(expr, "text", expr))
                or idx.dialect_options.get("postgresql", {}).get("using") in ("hnsw", "gin")
                for expr in idx.expressions
            )
        ]
        for idx in pg_indexes:
            table.indexes.remove(idx)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False), engine


def _configure_healthy_ai_state(monkeypatch: pytest.MonkeyPatch, session_factory, test_settings: Settings) -> None:
    mock_redis = MagicMock()
    mock_redis.ping.return_value = True
    mock_redis.keys.return_value = []
    mock_redis.llen.return_value = 0

    app.state.service_readiness = {"llm_gateway": True, "rag_pipeline": True}
    app.state.llm_gateway = object()
    mock_pipe = MagicMock()
    mock_pipe.retriever = object()
    mock_pipe.llm = app.state.llm_gateway
    app.state.rag_pipeline = mock_pipe

    monkeypatch.setattr("app.api.v1.health.SessionLocal", session_factory)
    monkeypatch.setattr("app.api.v1.health.get_redis", lambda: mock_redis)
    monkeypatch.setattr("app.api.v1.health.get_settings", lambda: test_settings)


class TestBugCandidateDiscoveryAnalyzersRun:
    """Verify BugCandidateDiscoveryService accurately reports executed vs skipped analyzers."""

    def test_uninstalled_cli_scanners_are_never_claimed_as_executed(self) -> None:
        svc = BugCandidateDiscoveryService()
        svc.semgrep_runner = MagicMock(is_available=MagicMock(return_value=False))
        svc.gitleaks_runner = MagicMock(
            is_available=MagicMock(return_value=False),
            is_excluded=MagicMock(return_value=False),
        )
        svc.osv_runner = MagicMock(is_available=MagicMock(return_value=False))

        py_analyzers = svc.analyzers_run("backend/app/service.py", scan_mode="standard")
        assert "StaticBugScanner" in py_analyzers
        assert "TaintAnalyzer" in py_analyzers
        assert "ConfigSecurityScanner" in py_analyzers
        assert "GitleaksBuiltin" in py_analyzers
        assert "GitleaksCLI" not in py_analyzers
        assert "Semgrep" not in py_analyzers
        assert "MultiLangSecurityScanner" not in py_analyzers
        assert "OSVScanner" not in py_analyzers
        assert "OSVBuiltin" not in py_analyzers
        assert "ChangeRiskAnalyzer" not in py_analyzers

        py_notes = svc.scanner_availability_notes("backend/app/service.py")
        assert any("Semgrep" in note and "did not run" in note for note in py_notes)
        assert any("Gitleaks" in note and "built-in" in note for note in py_notes)
        assert not any("OSV" in note for note in py_notes)

        req_analyzers = svc.analyzers_run("requirements.txt", scan_mode="change")
        assert "OSVBuiltin" in req_analyzers
        assert "OSVScanner" not in req_analyzers
        assert "ChangeRiskAnalyzer" in req_analyzers
        req_notes = svc.scanner_availability_notes("requirements.txt")
        assert any("OSV-Scanner" in note and "built-in" in note for note in req_notes)

        ts_analyzers = svc.analyzers_run("frontend/src/App.tsx", scan_mode="deep")
        assert "MultiLangSecurityScanner" in ts_analyzers
        assert "ChangeRiskAnalyzer" in ts_analyzers

    def test_available_cli_scanners_are_reported_accurately(self) -> None:
        svc = BugCandidateDiscoveryService()
        svc.semgrep_runner = MagicMock(is_available=MagicMock(return_value=True))
        svc.gitleaks_runner = MagicMock(
            is_available=MagicMock(return_value=True),
            is_excluded=MagicMock(return_value=False),
        )
        svc.osv_runner = MagicMock(is_available=MagicMock(return_value=True))

        analyzers = svc.analyzers_run("requirements.txt")
        assert "Semgrep" in analyzers
        assert "GitleaksCLI" in analyzers
        assert "GitleaksBuiltin" not in analyzers
        assert "OSVScanner" in analyzers
        assert "OSVBuiltin" not in analyzers
        assert svc.scanner_availability_notes("requirements.txt") == []

    def test_discover_candidates_with_metadata_short_circuits_empty_code(self) -> None:
        svc = BugCandidateDiscoveryService()
        empty_meta = svc.discover_candidates_with_metadata(
            file_path="app/empty.py",
            code_content="   \n",
        )
        assert empty_meta == {
            "candidates": [],
            "analyzers_run": [],
            "scanner_notes": [],
        }

        non_empty_meta = svc.discover_candidates_with_metadata(
            file_path="app/cfg.py",
            code_content="DEBUG = True\n",
        )
        assert len(non_empty_meta["candidates"]) >= 1
        assert "StaticBugScanner" in non_empty_meta["analyzers_run"]
        assert "ConfigSecurityScanner" in non_empty_meta["analyzers_run"]


class TestHealthScannerAndSandboxReadiness:
    """Verify /api/v1/health/ready honestly reports scanners and fails closed on sandbox."""

    def test_health_ready_fails_closed_for_container_without_docker_daemon(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session_factory, engine = _make_sqlite_session_factory()
        try:
            test_settings = Settings(
                _env_file=None,
                app_env="testing",
                app_commit_sha="sha-sandbox-down",
                sandbox_backend="container",
            )
            _configure_healthy_ai_state(monkeypatch, session_factory, test_settings)
            monkeypatch.setattr("app.api.v1.health.container_runtime_available", lambda: False)

            client = TestClient(app)
            res = client.get("/api/v1/health/ready")
            assert res.status_code == 200
            body = res.json()
            assert body["status"] == "degraded"
            assert body["operations"]["sandbox_backend_ok"] is False
        finally:
            engine.dispose()

    def test_health_ready_reports_container_ready_when_docker_available(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session_factory, engine = _make_sqlite_session_factory()
        try:
            test_settings = Settings(
                _env_file=None,
                app_env="testing",
                app_commit_sha="sha-sandbox-up",
                sandbox_backend="container",
            )
            _configure_healthy_ai_state(monkeypatch, session_factory, test_settings)
            monkeypatch.setattr("app.api.v1.health.container_runtime_available", lambda: True)

            client = TestClient(app)
            res = client.get("/api/v1/health/ready")
            assert res.status_code == 200
            body = res.json()
            assert body["status"] == "ready"
            assert body["operations"]["sandbox_backend_ok"] is True
        finally:
            engine.dispose()

    def test_health_ready_fails_closed_for_unconfigured_runner_backend(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        session_factory, engine = _make_sqlite_session_factory()
        try:
            test_settings = Settings(
                _env_file=None,
                app_env="testing",
                app_commit_sha="sha-runner-missing",
                sandbox_backend="runner",
                runner_base_url=None,
                runner_auth_secret=None,
                task_workspace_root=None,
            )
            _configure_healthy_ai_state(monkeypatch, session_factory, test_settings)

            client = TestClient(app)
            res = client.get("/api/v1/health/ready")
            assert res.status_code == 200
            body = res.json()
            assert body["status"] == "degraded"
            assert body["operations"]["sandbox_backend_ok"] is False
        finally:
            engine.dispose()

    def test_production_forbids_local_sandbox_backend(self, monkeypatch: pytest.MonkeyPatch) -> None:
        prod_settings = Settings(
            _env_file=None,
            app_env="production",
            jwt_secret="abcdefghijklmnopqrstuvwxyz012345",
            cookie_secure=True,
            cors_allowed_origins="https://app.example.com",
            sandbox_backend="local",
        )
        assert prod_settings.sandbox_backend == "container"

        monkeypatch.setattr("sandbox.factory.settings", prod_settings)
        with pytest.raises(SandboxSecurityError, match="strictly forbidden in production"):
            SandboxFactory.get_backend("local")

    @pytest.mark.parametrize(
        ("which_cmds", "working_module_tools", "working_cli_tools", "expected"),
        [
            # None installed or runnable -> all False
            (set(), set(), set(), {"ruff": False, "bandit": False, "semgrep": False, "gitleaks": False}),
            # Broken Python modules only (not runnable via -m ... --version) -> False
            (set(), set(), set(), {"ruff": False, "bandit": False, "semgrep": False, "gitleaks": False}),
            # python -m ruff/bandit --version succeeds -> True even without PATH binaries; semgrep/gitleaks need CLI
            (set(), {"ruff", "bandit"}, set(), {"ruff": True, "bandit": True, "semgrep": False, "gitleaks": False}),
            # Working PATH binaries for all 4 -> all True
            (
                {"ruff", "bandit", "semgrep", "gitleaks"},
                set(),
                {"ruff", "bandit", "semgrep", "gitleaks"},
                {"ruff": True, "bandit": True, "semgrep": True, "gitleaks": True},
            ),
            # Broken semgrep/gitleaks PATH shims (exit != 0) or fake Python modules -> False
            (
                {"semgrep", "gitleaks"},
                {"semgrep", "gitleaks"},
                set(),
                {"ruff": False, "bandit": False, "semgrep": False, "gitleaks": False},
            ),
        ],
    )
    def test_health_ready_scanner_availability_detection(
        self,
        monkeypatch: pytest.MonkeyPatch,
        which_cmds: set[str],
        working_module_tools: set[str],
        working_cli_tools: set[str],
        expected: dict[str, bool],
    ) -> None:
        session_factory, engine = _make_sqlite_session_factory()
        try:
            test_settings = Settings(
                _env_file=None,
                app_env="testing",
                sandbox_backend="local",
            )
            _configure_healthy_ai_state(monkeypatch, session_factory, test_settings)
            monkeypatch.setattr(
                "app.api.v1.health.shutil.which",
                lambda cmd: f"/usr/bin/{cmd}" if cmd in which_cmds else None,
            )

            def _fake_probe_run(cmd: list[str], **kwargs):
                if len(cmd) >= 3 and cmd[1] == "-m":
                    tool = cmd[2]
                    rc = 0 if tool in working_module_tools else 1
                else:
                    tool = Path(cmd[0]).name
                    rc = 0 if tool in working_cli_tools else 1
                return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="")

            monkeypatch.setattr("app.api.v1.health.subprocess.run", _fake_probe_run)

            client = TestClient(app)
            res = client.get("/api/v1/health/ready")
            assert res.status_code == 200
            assert res.json()["operations"]["scanner_availability"] == expected
        finally:
            engine.dispose()


class TestStaticReviewerAndProductionRequirementsParity:
    """Verify StaticReviewer fails loudly when tools fail and prod requirements remain clean."""

    def test_static_reviewer_raises_when_scanner_invocation_fails(self, monkeypatch: pytest.MonkeyPatch) -> None:
        reviewer = StaticReviewer()
        monkeypatch.setattr(
            "review.static_reviewer.subprocess.run",
            MagicMock(side_effect=OSError("No such file or directory")),
        )
        with pytest.raises(RuntimeError, match="ruff could not complete"):
            reviewer.run_scanner("ruff", "backend/app/main.py")

    def test_production_requirements_exclude_dev_and_scanner_packages(self) -> None:
        prod_text = (REPO_ROOT / "backend" / "requirements.txt").read_text(encoding="utf-8").lower()
        for forbidden in ("ruff", "bandit", "pytest", "pip-audit"):
            assert forbidden not in prod_text

    def test_startup_script_exports_commit_sha_from_marker_file(self, tmp_path: Path) -> None:
        startup_path = REPO_ROOT / "startup.sh"
        raw = startup_path.read_bytes()
        assert b"\r\n" not in raw
        text = raw.decode("utf-8")
        assert ".commit_sha" in text
        assert "APP_COMMIT_SHA" in text
        assert "commit=${APP_COMMIT_SHA:-unknown}" in text

        # Verify shell snippet extracts .commit_sha cleanly without spaces/newlines
        marker = tmp_path / ".commit_sha"
        marker.write_text("abc123def456\n", encoding="utf-8")
        proc = subprocess.run(
            [
                "bash",
                "-c",
                'unset APP_COMMIT_SHA; if [ -z "${APP_COMMIT_SHA:-}" ] && [ -f "$(pwd)/.commit_sha" ]; then '
                '_COMMIT_SHA_FROM_FILE=$(tr -d "[:space:]" < "$(pwd)/.commit_sha"); '
                'export APP_COMMIT_SHA="$_COMMIT_SHA_FROM_FILE"; fi; echo -n "$APP_COMMIT_SHA"',
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc.stdout == "abc123def456"
