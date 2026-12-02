"""Phase 9 regression tests for SYNC-013 Bug Hunter INSUFFICIENT_CONTEXT & provenance."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.errors import APIError, ErrorCode
from app.main import app
from app.models.analysis_run import AnalysisRun, AnalysisRunStatus
from app.models.code_chunk import CodeChunk
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.models.user import User
from app.repositories.analysis.bug_scans import BugScanRunRepository


def _seed_repo(
    db_session: Session,
    test_user: User,
    *,
    file_path: str = "src/payment.py",
    with_chunk: bool = False,
    chunk_content: str = "def charge(amount):\n    return amount * 100\n",
) -> tuple[Repository, RepositoryFile]:
    installation = GitHubInstallation(
        id=uuid4(),
        user_id=test_user.id,
        installation_id=f"inst_{uuid4().hex[:8]}",
        account_login=test_user.login,
        permissions={"contents": "read"},
    )
    db_session.add(installation)
    db_session.flush()

    repo = Repository(
        id=uuid4(),
        user_id=test_user.id,
        installation_id=installation.id,
        github_repo_id=f"repo_{uuid4().hex[:8]}",
        owner=test_user.login,
        name=f"bug-hunter-{uuid4().hex[:6]}",
        default_branch="main",
        sync_status=SyncStatus.SYNCED,
    )
    db_session.add(repo)
    db_session.flush()

    lines = chunk_content.splitlines()
    repo_file = RepositoryFile(
        id=uuid4(),
        repository_id=repo.id,
        path=file_path,
        language="python",
        size_bytes=len(chunk_content.encode("utf-8")),
        line_count=max(1, len(lines)),
        content_hash=f"hash_{uuid4().hex[:8]}",
    )
    db_session.add(repo_file)
    db_session.flush()

    if with_chunk:
        chunk = CodeChunk(
            id=uuid4(),
            repository_id=repo.id,
            file_id=repo_file.id,
            content=chunk_content,
            start_line=1,
            end_line=max(1, len(lines)),
            token_count=max(1, len(chunk_content.split())),
            embedding=[0.0] * 768,
            content_hash=f"chash_{uuid4().hex[:8]}",
        )
        db_session.add(chunk)

    db_session.commit()
    db_session.refresh(repo)
    db_session.refresh(repo_file)
    return repo, repo_file


def test_detect_bugs_returns_insufficient_context_with_zero_llm_calls_when_source_unavailable(
    client: TestClient,
    db_session: Session,
    test_user: User,
    auth_headers: dict[str, str],
) -> None:
    """Missing chunks + unavailable GitHub fallback must return INSUFFICIENT_CONTEXT without calling LLM or static scanners."""
    repo, _ = _seed_repo(db_session, test_user, with_chunk=False)

    llm_detect_mock = AsyncMock(side_effect=AssertionError("LLM service must not be called"))
    github_mock = SimpleNamespace(
        get_file_content=AsyncMock(
            side_effect=APIError(
                503,
                ErrorCode.SERVICE_UNAVAILABLE,
                "GitHub API rate limit / 403 forbidden",
                retryable=True,
            )
        )
    )
    static_mock = SimpleNamespace(
        scan=AsyncMock(side_effect=AssertionError("Static scanner must not run on empty context"))
    )

    prev_bug_svc = getattr(app.state, "bug_detection_service", None)
    prev_gh_svc = getattr(app.state, "github_source_service", None)
    prev_static_svc = getattr(app.state, "static_bug_scanner", None)
    app.state.bug_detection_service = SimpleNamespace(detect_bugs=llm_detect_mock)
    app.state.github_source_service = github_mock
    app.state.static_bug_scanner = static_mock

    try:
        resp = client.post(
            f"/api/v1/repositories/{repo.id}/detect-bugs",
            json={
                "target": {"type": "file", "path": "src/payment.py"},
                "include_static": True,
                "include_ai": True,
                "options": {"persist_run": True},
            },
            headers=auth_headers,
        )
    finally:
        app.state.bug_detection_service = prev_bug_svc
        app.state.github_source_service = prev_gh_svc
        app.state.static_bug_scanner = prev_static_svc

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "INSUFFICIENT_CONTEXT"
    assert data["source_analyzed"] is False
    assert data["source_provenance"] == "none"
    assert data["analyzers_run"] == []
    assert data["findings"] == []
    assert data["total_findings"] == 0
    assert data["static_findings_count"] == 0
    assert data["ai_findings_count"] == 0
    assert len(data["missing_context"]) >= 1
    llm_detect_mock.assert_not_awaited()
    static_mock.scan.assert_not_awaited()

    persisted_run = db_session.query(AnalysisRun).filter(AnalysisRun.id == UUID(data["run_id"])).first()
    assert persisted_run is not None
    assert persisted_run.status == AnalysisRunStatus.INSUFFICIENT_CONTEXT.value
    assert persisted_run.completed_at is not None
    assert persisted_run.error_message


def test_detect_bugs_returns_insufficient_context_on_github_timeout(
    client: TestClient,
    db_session: Session,
    test_user: User,
    auth_headers: dict[str, str],
) -> None:
    """GitHub timeout on chunkless file triggers INSUFFICIENT_CONTEXT and never fakes a clean COMPLETED scan."""
    repo, _ = _seed_repo(db_session, test_user, with_chunk=False)

    llm_detect_mock = AsyncMock(side_effect=AssertionError("LLM must not be invoked on GitHub timeout"))
    github_mock = SimpleNamespace(
        get_file_content=AsyncMock(side_effect=TimeoutError("Timed out reading from GitHub"))
    )

    prev_bug_svc = getattr(app.state, "bug_detection_service", None)
    prev_gh_svc = getattr(app.state, "github_source_service", None)
    app.state.bug_detection_service = SimpleNamespace(detect_bugs=llm_detect_mock)
    app.state.github_source_service = github_mock

    try:
        resp = client.post(
            f"/api/v1/repositories/{repo.id}/detect-bugs",
            json={
                "target": {"type": "file", "path": "src/payment.py"},
                "include_static": True,
                "include_ai": True,
                "options": {"persist_run": False},
            },
            headers=auth_headers,
        )
    finally:
        app.state.bug_detection_service = prev_bug_svc
        app.state.github_source_service = prev_gh_svc

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "INSUFFICIENT_CONTEXT"
    assert data["source_analyzed"] is False
    assert data["analyzers_run"] == []
    llm_detect_mock.assert_not_awaited()


def test_bug_scan_repository_persists_and_reopens_insufficient_context(
    db_session: Session,
    test_user: User,
) -> None:
    """BugScanRunRepository saves terminal completed_at, error_message, and provenance metadata for INSUFFICIENT_CONTEXT."""
    repo, _ = _seed_repo(db_session, test_user, with_chunk=False)
    scan_repo = BugScanRunRepository(db_session)

    run = scan_repo.save_bug_scan_run(
        repository_id=repo.id,
        target_path="src/payment.py",
        findings=[],
        status=AnalysisRunStatus.INSUFFICIENT_CONTEXT.value,
        user_id=test_user.id,
        error_message="Source code unavailable (github_fallback_unavailable)",
        missing_context=["Source code unavailable for 'src/payment.py'."],
        source_analyzed=False,
        source_provenance="none",
        analyzers_run=[],
        scanner_notes=[],
    )
    assert run.status == AnalysisRunStatus.INSUFFICIENT_CONTEXT.value
    assert run.completed_at is not None
    assert run.error_message == "Source code unavailable (github_fallback_unavailable)"

    reopened = scan_repo.reopen_bug_scan(run.id, repository_id=repo.id)
    assert reopened is not None
    assert reopened["status"] == "INSUFFICIENT_CONTEXT"
    assert reopened["source_analyzed"] is False
    assert reopened["source_provenance"] == "none"
    assert reopened["analyzers_run"] == []
    assert reopened["scanner_notes"] == []
    assert reopened["missing_context"] == ["Source code unavailable for 'src/payment.py'."]
    assert reopened["error_message"] == "Source code unavailable (github_fallback_unavailable)"


def test_detect_bugs_chunkless_repo_succeeds_via_github_fallback_and_separates_scanner_notes(
    client: TestClient,
    db_session: Session,
    test_user: User,
    auth_headers: dict[str, str],
) -> None:
    """Chunkless repo resolved via github_fallback runs analyzers, returns COMPLETED, and separates scanner_notes."""
    repo, _ = _seed_repo(db_session, test_user, with_chunk=False)

    github_source = (
        "def divide(a, b):\n"
        "    return a / b\n"
    )
    github_mock = SimpleNamespace(
        get_file_content=AsyncMock(
            return_value=SimpleNamespace(
                path="src/payment.py",
                content=github_source,
                commit_sha="deadbeef1234",
                ref="main",
                language="python",
                is_binary=False,
                from_cache=False,
            )
        )
    )
    llm_detect_mock = AsyncMock(
        return_value={
            "findings": [],
            "missing_context": [],
        }
    )

    prev_bug_svc = getattr(app.state, "bug_detection_service", None)
    prev_gh_svc = getattr(app.state, "github_source_service", None)
    app.state.bug_detection_service = SimpleNamespace(detect_bugs=llm_detect_mock)
    app.state.github_source_service = github_mock

    try:
        resp = client.post(
            f"/api/v1/repositories/{repo.id}/detect-bugs",
            json={
                "target": {"type": "file", "path": "src/payment.py"},
                "include_static": True,
                "include_ai": True,
                "options": {"persist_run": True},
            },
            headers=auth_headers,
        )
    finally:
        app.state.bug_detection_service = prev_bug_svc
        app.state.github_source_service = prev_gh_svc

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "COMPLETED"
    assert data["source_analyzed"] is True
    assert data["source_provenance"] == "github_fallback"
    assert "BuiltinStaticBugScanner" in data["analyzers_run"]
    assert "AIReasoning" in data["analyzers_run"]
    assert len(data["analyzers_run"]) >= 3
    for note in data["scanner_notes"]:
        assert note not in data["missing_context"]
    llm_detect_mock.assert_awaited_once()


def test_detect_bugs_clean_db_chunk_file_distinguished_from_insufficient_context(
    client: TestClient,
    db_session: Session,
    test_user: User,
    auth_headers: dict[str, str],
) -> None:
    """Clean indexed file returns COMPLETED with source_analyzed=True and source_provenance='db_chunk'."""
    repo, _ = _seed_repo(
        db_session,
        test_user,
        with_chunk=True,
        chunk_content="def add(x: int, y: int) -> int:\n    return x + y\n",
    )

    llm_detect_mock = AsyncMock(return_value={"findings": []})
    prev_bug_svc = getattr(app.state, "bug_detection_service", None)
    app.state.bug_detection_service = SimpleNamespace(detect_bugs=llm_detect_mock)

    try:
        resp = client.post(
            f"/api/v1/repositories/{repo.id}/detect-bugs",
            json={
                "target": {"type": "file", "path": "src/payment.py"},
                "include_static": True,
                "include_ai": True,
                "options": {"persist_run": False},
            },
            headers=auth_headers,
        )
    finally:
        app.state.bug_detection_service = prev_bug_svc

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "COMPLETED"
    assert data["source_analyzed"] is True
    assert data["source_provenance"] == "db_chunk"
    assert data["total_findings"] == 0
    assert "BuiltinStaticBugScanner" in data["analyzers_run"]
    assert "AIReasoning" in data["analyzers_run"]
