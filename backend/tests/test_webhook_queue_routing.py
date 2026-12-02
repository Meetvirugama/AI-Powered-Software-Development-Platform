"""Regression tests for SYNC-009: Push webhook routing through sync_jobs queue."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.orm import Session

from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.sync_job import SyncJob, SyncJobStatus
from app.models.user import User
from app.models.webhook_event import GitHubWebhookEvent
from app.services.webhook_handlers import PushEventHandler, RetryableWebhookError


def _seed_push_repo(db_session: Session, *, last_sha: str = "sha_initial") -> Repository:
    uid = uuid.uuid4().hex[:8]
    user = User(
        id=uuid.uuid4(),
        github_id=f"gh_push_{uid}",
        login=f"pushdev_{uid}",
        email=f"push_{uid}@example.com",
    )
    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id=f"inst_push_{uid}",
        account_login=user.login,
    )
    repo = Repository(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id=inst.id,
        github_repo_id=str(uuid.uuid4().int)[:10],
        owner=user.login,
        name=f"push-repo-{uid}",
        default_branch="main",
        sync_status=SyncStatus.SYNCED,
        auto_sync_enabled=True,
        last_indexed_commit_sha=last_sha,
    )
    db_session.add_all([user, inst, repo])
    db_session.commit()
    return repo


@pytest.mark.asyncio
async def test_push_webhook_enqueues_sync_job_with_target_commit_sha_without_inline_sync(
    db_session: Session,
) -> None:
    repo = _seed_push_repo(db_session)
    after_sha = "abcdef1234567890abcdef1234567890abcdef12"
    event = GitHubWebhookEvent(
        id=uuid.uuid4(),
        delivery_id=f"deliv_q_{uuid.uuid4().hex[:8]}",
        event_type="push",
        available_at=datetime.now(timezone.utc),
        github_repo_id=repo.github_repo_id,
        payload={
            "ref": "refs/heads/main",
            "after": after_sha,
            "repository": {"id": int(repo.github_repo_id)},
        },
    )
    db_session.add(event)
    db_session.commit()

    enqueued: list[tuple[str, str]] = []
    fake_redis = MagicMock()
    fake_redis.rpush.side_effect = lambda q, payload: enqueued.append((q, payload))

    mock_gh = AsyncMock()
    mock_gh.get_branch.return_value = {"commit": {"sha": after_sha}}

    with (
        patch("app.services.webhook_handlers.get_redis", return_value=fake_redis),
        patch("app.services.sync_worker.process_sync_job", new_callable=AsyncMock) as mock_process,
    ):
        result = await PushEventHandler().handle(event, db_session, github_service=mock_gh)

    mock_process.assert_not_awaited()
    assert result["status"] == "push_sync_queued"
    assert result["commit_sha"] == after_sha

    assert len(enqueued) == 1
    q_name, raw_payload = enqueued[0]
    assert q_name == "sync_jobs"
    payload = json.loads(raw_payload)
    assert payload["job_id"] == result["job_id"]
    assert payload["repository_id"] == str(repo.id)
    assert payload["target_commit_sha"] == after_sha

    job = db_session.get(SyncJob, uuid.UUID(result["job_id"]))
    assert job is not None
    assert job.status == SyncJobStatus.QUEUED
    assert job.commit_sha == after_sha

    db_session.refresh(repo)
    assert repo.sync_status == SyncStatus.SYNCING


@pytest.mark.asyncio
async def test_push_webhook_maps_queue_503_to_retryable_webhook_error(
    db_session: Session,
) -> None:
    repo = _seed_push_repo(db_session)
    after_sha = "1111111111111111111111111111111111111111"
    event = GitHubWebhookEvent(
        id=uuid.uuid4(),
        delivery_id=f"deliv_503_{uuid.uuid4().hex[:8]}",
        event_type="push",
        available_at=datetime.now(timezone.utc),
        github_repo_id=repo.github_repo_id,
        payload={
            "ref": "refs/heads/main",
            "after": after_sha,
            "repository": {"id": int(repo.github_repo_id)},
        },
    )
    db_session.add(event)
    db_session.commit()

    failing_redis = MagicMock()
    failing_redis.rpush.side_effect = ConnectionError("Redis queue unreachable")

    with patch("app.services.webhook_handlers.get_redis", return_value=failing_redis):
        with pytest.raises(RetryableWebhookError, match="Sync queue unavailable"):
            await PushEventHandler().handle(event, db_session)

    db_session.refresh(repo)
    assert repo.sync_status == SyncStatus.FAILED


@pytest.mark.asyncio
async def test_push_webhook_stale_commit_ignored_before_queueing(
    db_session: Session,
) -> None:
    repo = _seed_push_repo(db_session, last_sha="newer_head_sha")
    event = GitHubWebhookEvent(
        id=uuid.uuid4(),
        delivery_id=f"deliv_stale_{uuid.uuid4().hex[:8]}",
        event_type="push",
        available_at=datetime.now(timezone.utc),
        github_repo_id=repo.github_repo_id,
        payload={
            "ref": "refs/heads/main",
            "after": "older_stale_sha",
            "repository": {"id": int(repo.github_repo_id)},
        },
    )
    db_session.add(event)
    db_session.commit()

    mock_gh = AsyncMock()
    mock_gh.get_branch.return_value = {"commit": {"sha": "newer_head_sha"}}
    fake_redis = MagicMock()

    with patch("app.services.webhook_handlers.get_redis", return_value=fake_redis):
        result = await PushEventHandler().handle(event, db_session, github_service=mock_gh)

    assert result["status"] == "ignored_stale_commit"
    fake_redis.rpush.assert_not_called()
