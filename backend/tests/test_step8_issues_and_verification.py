"""Regression TDD tests for Step 8 snapshot arg compatibility (BUG-07) and GitHub issue fallback (POLISH-03)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def test_load_intelligence_snapshot_accepts_both_one_and_two_arguments(tmp_path):
    """BUG-07: TaskExecutionOrchestrator._load_intelligence_snapshot works with 1 or 2 arguments."""
    from app.services.task_execution_orchestrator import TaskExecutionOrchestrator
    from sandbox.workspace_manager import WorkspaceManager

    orch = TaskExecutionOrchestrator(workspace_manager=WorkspaceManager(base_workspaces_dir=tmp_path))
    rid = uuid.uuid4()
    assert orch._load_intelligence_snapshot(rid) is None
    assert orch._load_intelligence_snapshot(rid, MagicMock()) is None


@pytest.mark.asyncio
async def test_create_github_issue_falls_back_to_source_service_when_app_github_service_missing(monkeypatch):
    """POLISH-03: create_github_issue publishes via GitHubSourceService fallback when app.state.github_service is None."""
    from app.api.v1 import issues as issues_api
    from app.integrations.github.base import GitHubIssueData
    from app.schemas.plan import GitHubIssueCreateRequest

    repo = SimpleNamespace(
        id=uuid.uuid4(),
        owner="acme",
        name="demo",
        user_id=uuid.uuid4(),
        installation_id=None,
        default_branch="main",
    )
    user_id = repo.user_id
    fake_request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(github_service=None)))

    monkeypatch.setattr(issues_api, "ensure_min_role", lambda *_a, **_kw: None)
    monkeypatch.setattr(issues_api, "_resolve_installation_number", lambda _db, _repo: None)

    persisted_issue = SimpleNamespace(
        id=uuid.uuid4(),
        repository_id=repo.id,
        issue_number=88,
        title="Fix null check",
        body="Body text",
        state="open",
        labels=["ai-finding"],
        html_url="https://github.com/acme/demo/issues/88",
        author="octocat",
        origin_finding_id=None,
        created_at=None,
        updated_at=None,
    )
    created_task = SimpleNamespace(id=uuid.uuid4(), title="Fix null check", status="CREATED")

    async def _run_db_stub(_db, fn, *args, **kwargs):
        if fn is issues_api._owned_repository:
            return repo, user_id
        if fn is issues_api._resolve_installation_number:
            return None
        return fn(*args, **kwargs)

    monkeypatch.setattr(issues_api, "run_db", _run_db_stub)
    monkeypatch.setattr(
        issues_api,
        "TaskRepository",
        lambda _db: SimpleNamespace(
            get_active_task_by_finding=lambda _fid: None,
            upsert_github_issue=lambda **_kw: (persisted_issue, True),
            create_task=lambda **_kw: created_task,
        ),
    )

    remote_issue = GitHubIssueData(
        number=88,
        title="Fix null check",
        body="Body text",
        state="open",
        html_url="https://github.com/acme/demo/issues/88",
        labels=["ai-finding"],
        author="octocat",
    )

    fallback_mock = AsyncMock(return_value=remote_issue)
    monkeypatch.setattr(
        "app.integrations.github.source_service.GitHubSourceService.create_issue_for_repo",
        fallback_mock,
        raising=False,
    )

    fake_db = MagicMock()
    fake_db.scalar.return_value = 0

    res = await issues_api.create_github_issue(
        repository_id=repo.id,
        payload=GitHubIssueCreateRequest(title="Fix null check", body="Body text", create_task=True),
        request=fake_request,  # type: ignore[arg-type]
        db=fake_db,
    )

    fallback_mock.assert_awaited_once()
    assert res.issue.published_to_github is True
    assert res.issue.issue_number == 88
