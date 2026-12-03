"""backend/tests/test_prompt_to_plan_api.py

Integration test for POST /api/v1/tasks/prompt-to-plan:
Universal natural-language intake -> Intent routing -> Plan generation -> PlanCritic audit.
"""

from __future__ import annotations

import uuid
import pytest
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.task import AgentTask, TaskStatus


def _seed_repo(db_session, user_id, name="test-repo", lang="python"):
    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=user_id,
        installation_id=f"inst_{uuid.uuid4().hex[:8]}",
        account_login="testuser",
        permissions={"contents": "write", "pull_requests": "write"},
    )
    db_session.add(inst)
    db_session.flush()

    repo = Repository(
        id=uuid.uuid4(),
        user_id=user_id,
        installation_id=inst.id,
        github_repo_id=f"gh_{uuid.uuid4().hex[:8]}",
        owner="testuser",
        name=name,
        default_branch="main",
        language=lang,
        sync_status=SyncStatus.SYNCED,
    )
    db_session.add(repo)
    db_session.commit()
    return repo


def test_prompt_to_plan_happy_path(client, db_session, test_user, auth_headers):
    repo = _seed_repo(db_session, test_user.id, name="test-repo-happy", lang="python")

    payload = {
        "repository_id": str(repo.id),
        "prompt": "Fix critical SQL injection vulnerability in src/profile.py and add regression tests",
        "auto_create_task": True,
    }

    resp = client.post(
        "/api/v1/tasks/prompt-to-plan",
        json=payload,
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()

    assert data["task_id"] is not None
    assert data["repository_id"] == str(repo.id)
    assert data["ambiguity_detected"] is False

    # Check intent analysis
    intent = data["intent_analysis"]
    assert intent["primary_intent"] in ("security_fix", "bug_fix")
    assert "security" in intent["affected_layers"]

    # Check plan
    plan = data["plan"]
    assert len(plan["steps"]) >= 1

    # Check critic review
    critic = data["critic_review"]
    assert "is_approved" in critic
    assert critic["score"] >= 0.70


def test_prompt_to_plan_detects_ambiguity(client, db_session, test_user, auth_headers):
    repo = _seed_repo(db_session, test_user.id, name="test-repo-ambig", lang="typescript")

    payload = {
        "repository_id": str(repo.id),
        "prompt": "make it better",
        "auto_create_task": True,
    }

    resp = client.post(
        "/api/v1/tasks/prompt-to-plan",
        json=payload,
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()

    assert data["task_id"] is None
    assert data["ambiguity_detected"] is True
    assert len(data["clarifications"]) > 0


def test_regenerate_branch_plan_uses_last_indexed_commit(client, db_session, test_user, auth_headers):
    repo = _seed_repo(db_session, test_user.id)
    response = client.post(
        "/api/v1/tasks/prompt-to-plan",
        json={"repository_id": str(repo.id), "prompt": "Generate unit tests for validation services", "auto_create_task": True},
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text
    task_id = response.json()["task_id"]
    revision = "a" * 40
    repo.last_indexed_commit_sha = revision
    db_session.commit()

    response = client.post(f"/api/v1/tasks/{task_id}/plan", json={}, headers=auth_headers)
    assert response.status_code == 200, response.text
    assert response.json()["base_revision"] == revision
    assert response.json()["plan_version"] == 2


def test_approve_task_plan_without_plan_version_uses_task_plan_version(client, db_session, test_user, auth_headers):
    """P0.1: Omitting plan_version in POST /approve must use task.plan_version instead of crashing."""
    repo = _seed_repo(db_session, test_user.id, name="test-repo-approve-default", lang="python")
    resp = client.post(
        "/api/v1/tasks/prompt-to-plan",
        json={
            "repository_id": str(repo.id),
            "prompt": "Fix bug in src/profile.py validation logic and add unit tests",
            "auto_create_task": True,
        },
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    task_id = resp.json()["task_id"]
    assert task_id is not None

    approve_resp = client.post(
        f"/api/v1/tasks/{task_id}/approve",
        json={"decision": "APPROVE"},
        headers=auth_headers,
    )
    assert approve_resp.status_code == 200, approve_resp.text
    assert approve_resp.json()["approved_plan_version"] == 1


def test_get_task_workflow_status_reads_completed_at_from_execution(client, db_session, test_user, auth_headers):
    """P0.1: Fallback workflow-status must read completed_at from TaskExecution."""
    from datetime import UTC, datetime
    from app.models.task import TaskExecution

    repo = _seed_repo(db_session, test_user.id, name="test-repo-wf-completed", lang="python")
    resp = client.post(
        "/api/v1/tasks/prompt-to-plan",
        json={
            "repository_id": str(repo.id),
            "prompt": "Update src/profile.py helper and verify tests",
            "auto_create_task": True,
        },
        headers=auth_headers,
    )
    assert resp.status_code == 200, resp.text
    task_id = uuid.UUID(resp.json()["task_id"])

    task_row = db_session.get(AgentTask, task_id)
    assert task_row is not None
    task_row.status = TaskStatus.READY_FOR_PUBLICATION.value
    completed_ts = datetime(2026, 1, 15, 12, 30, 0, tzinfo=UTC)
    db_session.add(
        TaskExecution(
            task_id=task_id,
            attempt_number=1,
            status="SUCCEEDED",
            completed_at=completed_ts,
        )
    )
    db_session.commit()

    wf_resp = client.get(f"/api/v1/tasks/{task_id}/workflow-status", headers=auth_headers)
    assert wf_resp.status_code == 200, wf_resp.text
    data = wf_resp.json()
    assert data["status"] == "COMPLETED"
    assert data["completed_at"] is not None
    assert "2026-01-15T12:30:00" in data["completed_at"]
