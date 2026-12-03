"""Regression tests for the Module 3 (GitHub & repository management) and Module 4
(repository intelligence) audit fixes.

Covers:
- GET /repositories exposes the true total in X-Total-Count (dashboard pagination).
- Sync jobs record stage / failure reason and are readable via /sync-jobs.
- Repository metrics endpoint (languages, symbols by kind, top symbols).
- Symbol listing filters.
- Dot-file paths (".github/...") are no longer mangled by path normalisation.
- FileWalker: secret files skipped, nested .gitignore honoured, language + category set.
"""

from __future__ import annotations

import os
import socket
import uuid
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import event, inspect

from app.core.security import create_access_token
from app.models.code_symbol import CodeSymbol
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.models.sync_job import SyncJob, SyncJobStage, SyncJobStatus
from app.models.task import GitHubIssue, Task
from app.models.user import User
from app.repositories.repository_repository import RepositoryRepository, normalize_repo_path
from app.repositories.task_repository import TaskRepository
from scanner.walker import FileWalker, classify_file, is_secret_file


def _seed_user_with_repos(db_session, count: int = 1):
    user = User(id=uuid.uuid4(), github_id=f"gh_{uuid.uuid4().hex[:8]}", login=f"m3_{uuid.uuid4().hex[:6]}")
    db_session.add(user)
    db_session.flush()
    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id=str(uuid.uuid4().int % 10**9),
        account_login=user.login,
        permissions={},
    )
    db_session.add(inst)
    db_session.flush()
    repos = []
    for i in range(count):
        repo = Repository(
            id=uuid.uuid4(),
            user_id=user.id,
            installation_id=inst.id,
            github_repo_id=f"repo_{uuid.uuid4().hex[:8]}",
            owner=user.login,
            name=f"repo{i}",
            default_branch="main",
        )
        db_session.add(repo)
        repos.append(repo)
    db_session.commit()
    token, _ = create_access_token(str(user.id))
    return user, repos, {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# Module 3
# ---------------------------------------------------------------------------

def test_list_repositories_reports_true_total_in_header(client: TestClient, db_session) -> None:
    _, _, headers = _seed_user_with_repos(db_session, count=7)
    resp = client.get("/api/v1/repositories?page=1&page_size=6", headers=headers)
    assert resp.status_code == 200
    assert len(resp.json()) == 6
    assert resp.headers["x-total-count"] == "7"

    page2 = client.get("/api/v1/repositories?page=2&page_size=6", headers=headers)
    assert len(page2.json()) == 1


def test_default_repository_list_is_bounded(client: TestClient, db_session) -> None:
    _, repos, headers = _seed_user_with_repos(db_session, count=105)
    created_at = datetime.now(timezone.utc)
    for repo in repos:
        repo.created_at = created_at
    db_session.commit()
    first = client.get("/api/v1/repositories", headers=headers)
    second = client.get("/api/v1/repositories?page=2", headers=headers)
    assert first.status_code == second.status_code == 200
    assert first.headers["x-total-count"] == second.headers["x-total-count"] == "105"
    first_ids = [item["id"] for item in first.json()]
    second_ids = [item["id"] for item in second.json()]
    assert len(first_ids) == 100 and len(second_ids) == 5
    assert first_ids + second_ids == sorted((str(repo.id) for repo in repos), reverse=True)


def test_repository_issues_paginate_after_filtering(client: TestClient, db_session) -> None:
    _, (repo,), headers = _seed_user_with_repos(db_session)
    db_session.add_all([
        GitHubIssue(
            repository_id=repo.id, issue_number=number, title=f"Issue {number}",
            html_url=f"https://github.com/owner/repo/issues/{number}",
            state="open" if number <= 52 else "closed",
        )
        for number in range(1, 55)
    ])
    db_session.commit()
    path = f"/api/v1/repositories/{repo.id}/issues"
    response = client.get(path, headers=headers, params={"state": "open", "page": 2})
    assert response.status_code == 200
    assert response.headers["x-total-count"] == "52"
    assert [issue["issue_number"] for issue in response.json()] == [2, 1]


def test_sync_jobs_endpoint_exposes_stage_and_failure_reason(client: TestClient, db_session) -> None:
    user, (repo,), headers = _seed_user_with_repos(db_session)
    started = datetime.now(timezone.utc) - timedelta(seconds=30)
    job = SyncJob(
        repository_id=repo.id,
        user_id=user.id,
        status=SyncJobStatus.FAILED,
        stage=SyncJobStage.FAILED.value,
        error_message="RuntimeError: clone failed",
        started_at=started,
        finished_at=started + timedelta(seconds=12),
    )
    repo.sync_status = SyncStatus.FAILED
    db_session.add(job)
    db_session.commit()

    listing = client.get(f"/api/v1/repositories/{repo.id}/sync-jobs", headers=headers)
    assert listing.status_code == 200
    latest = listing.json()[0]
    assert latest["status"] == "FAILED"
    assert latest["error_message"] == "RuntimeError: clone failed"
    assert latest["duration_seconds"] == 12

    detail = client.get(f"/api/v1/repositories/{repo.id}/sync-jobs/{job.id}", headers=headers)
    assert detail.status_code == 200

    # The failure reason is surfaced on the repository itself for the dashboard card.
    repo_resp = client.get(f"/api/v1/repositories/{repo.id}", headers=headers)
    assert repo_resp.json()["last_sync_error"] == "RuntimeError: clone failed"


def test_sync_jobs_are_tenant_isolated(client: TestClient, db_session) -> None:
    _, (repo,), _ = _seed_user_with_repos(db_session)
    _, _, other_headers = _seed_user_with_repos(db_session)
    resp = client.get(f"/api/v1/repositories/{repo.id}/sync-jobs", headers=other_headers)
    assert resp.status_code == 404


def test_metrics_and_symbol_filters(client: TestClient, db_session) -> None:
    _, (repo,), headers = _seed_user_with_repos(db_session)
    py_file = RepositoryFile(
        id=uuid.uuid4(), repository_id=repo.id, path="src/app.py", language="Python",
        size_bytes=100, line_count=40, content_hash="h1",
    )
    md_file = RepositoryFile(
        id=uuid.uuid4(), repository_id=repo.id, path="README.md", language=None,
        size_bytes=10, line_count=3, content_hash="h2",
    )
    db_session.add_all([py_file, md_file])
    db_session.flush()
    db_session.add_all(
        [
            CodeSymbol(id=uuid.uuid4(), file_id=py_file.id, repository_id=repo.id, name="main",
                       kind="function", start_line=1, end_line=5, importance_score=0.9),
            CodeSymbol(id=uuid.uuid4(), file_id=py_file.id, repository_id=repo.id, name="Service",
                       kind="class", start_line=6, end_line=40, importance_score=0.4),
        ]
    )
    db_session.commit()

    metrics = client.get(f"/api/v1/repositories/{repo.id}/metrics", headers=headers)
    assert metrics.status_code == 200
    body = metrics.json()
    assert body["file_count"] == 2
    assert body["total_lines"] == 43
    assert body["symbols_by_kind"] == {"function": 1, "class": 1}
    assert body["languages"][0]["language"] == "Python"
    assert body["top_symbols"][0]["name"] == "main"

    only_classes = client.get(f"/api/v1/repositories/{repo.id}/symbols?kind=class", headers=headers)
    assert [s["name"] for s in only_classes.json()["items"]] == ["Service"]
    by_name = client.get(f"/api/v1/repositories/{repo.id}/symbols?q=mai", headers=headers)
    assert [s["name"] for s in by_name.json()["items"]] == ["main"]


def test_task_search_paginates_matches_beyond_first_200_rows(client: TestClient, db_session) -> None:
    user, (repo,), headers = _seed_user_with_repos(db_session)
    old = datetime.now(timezone.utc) - timedelta(days=2)
    tasks = [
        Task(repository_id=repo.id, user_id=user.id, title="Deploy_100%", created_at=old),
        Task(repository_id=repo.id, user_id=user.id, title="Description match", description="DEPLOY_100%",
             created_at=old - timedelta(days=1)),
    ]
    db_session.add_all(tasks + [
        Task(repository_id=repo.id, user_id=user.id, title="DeployX100x") for _ in range(201)
    ])
    db_session.commit()
    response = client.get("/api/v1/tasks", headers=headers,
                          params={"search": " deploy_100% ", "page": 2, "page_size": 1})
    assert response.status_code == 200
    assert response.json()["total"] == 2
    assert [item["task_id"] for item in response.json()["items"]] == [str(tasks[1].id)]

    response = client.get("/api/v1/tasks", headers=headers, params={"search": str(tasks[0].id)[5:16]})
    assert response.status_code == 200
    assert [item["task_id"] for item in response.json()["items"]] == [str(tasks[0].id)]
    db_session.expire_all()
    task = TaskRepository(db_session).get_task(tasks[0].id, user_id=user.id, load_relations=False)
    assert {"plans", "approvals", "workspace", "events"} <= inspect(task).unloaded


@pytest.fixture(params=["fake", "live"])
def metrics_caches(request, fake_redis, monkeypatch):
    if request.param == "fake":
        class OfflineCache:
            def get(self, *_args):
                raise RedisConnectionError("Redis unavailable")

            setex = get

        yield fake_redis, OfflineCache()
        return

    redis_url = os.environ.get("PERF_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("PERF_TEST_REDIS_URL is not configured")
    with ExitStack() as stack:
        cache = stack.enter_context(Redis.from_url(redis_url, decode_responses=True, socket_timeout=1))
        assert cache.ping()
        # Reserve a loopback port without listening so the real Redis client gets a refused connection.
        port = stack.enter_context(socket.socket())
        port.bind(("127.0.0.1", 0))
        offline = stack.enter_context(Redis(
            host="127.0.0.1", port=port.getsockname()[1], socket_connect_timeout=0.5, socket_timeout=0.5,
        ))
        monkeypatch.setattr("app.api.v1.repositories.get_redis", lambda: cache)
        yield cache, offline


def test_metrics_cache_and_etag_skip_aggregate_queries(client: TestClient, db_session, metrics_caches, monkeypatch) -> None:
    cache, offline = metrics_caches
    _, (repo,), headers = _seed_user_with_repos(db_session)
    repo.last_indexed_commit_sha = "a" * 40
    db_session.commit()
    url = f"/api/v1/repositories/{repo.id}/metrics"
    statements = []

    def count_aggregate_queries(_conn, _cursor, statement, _params, _context, _many):
        if "count(" in statement.lower():
            statements.append(statement)

    connection = db_session.connection()
    event.listen(connection, "before_cursor_execute", count_aggregate_queries)
    try:
        fresh = client.get(url, headers=headers)
        assert fresh.status_code == 200
        assert len(statements) == 4
        key = f"repo:metrics:{repo.id}:{fresh.headers['etag']}"
        assert cache.get(key) is not None
        if isinstance(cache, Redis):
            assert 0 < cache.ttl(key) <= 300

        statements.clear()
        cached = client.get(url, headers=headers)
        assert cached.json() == fresh.json()
        conditional = client.get(url, headers={**headers, "If-None-Match": fresh.headers["etag"]})
        assert conditional.status_code == 304 and not conditional.content
        assert conditional.headers["etag"] == fresh.headers["etag"]
        assert statements == []

        repo.last_indexed_commit_sha = "b" * 40
        db_session.commit()
        changed = client.get(url, headers={**headers, "If-None-Match": fresh.headers["etag"]})
        assert changed.status_code == 200
        assert changed.headers["etag"] != fresh.headers["etag"]
        assert changed.json()["last_indexed_commit_sha"] == "b" * 40
        assert len(statements) == 4

        monkeypatch.setattr("app.api.v1.repositories.get_redis", lambda: offline)
        statements.clear()
        fallback = client.get(url, headers=headers)
        assert fallback.json() == changed.json()
        assert len(statements) == 4
    finally:
        event.remove(connection, "before_cursor_execute", count_aggregate_queries)


def test_dot_file_paths_are_not_mangled(db_session) -> None:
    assert normalize_repo_path(".github/workflows/ci.yml") == ".github/workflows/ci.yml"
    assert normalize_repo_path("./src/app.py") == "src/app.py"

    _, (repo,), _ = _seed_user_with_repos(db_session)
    db_session.add(
        RepositoryFile(
            id=uuid.uuid4(), repository_id=repo.id, path=".github/workflows/ci.yml", language=None,
            size_bytes=10, line_count=2, content_hash="h",
        )
    )
    db_session.commit()
    found = RepositoryRepository(db_session).get_file_by_path(repo.id, ".github/workflows/ci.yml")
    assert found is not None


def test_file_path_filter_treats_underscore_literally(db_session) -> None:
    _, (repo,), _ = _seed_user_with_repos(db_session)
    for path in ("my_mod.py", "myXmod.py"):
        db_session.add(
            RepositoryFile(
                id=uuid.uuid4(), repository_id=repo.id, path=path, language="Python",
                size_bytes=1, line_count=1, content_hash=path,
            )
        )
    db_session.commit()
    files, total = RepositoryRepository(db_session).list_files(repo.id, 0, 50, path="my_mod")
    assert total == 1 and files[0].path == "my_mod.py"


# ---------------------------------------------------------------------------
# Module 4
# ---------------------------------------------------------------------------

def _write(root, rel: str, content: str = "x = 1\n") -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def test_walker_skips_secret_files_but_keeps_templates(tmp_path) -> None:
    _write(tmp_path, ".env", "API_KEY=real")
    _write(tmp_path, ".env.production", "API_KEY=real")
    _write(tmp_path, ".env.example", "API_KEY=")
    _write(tmp_path, "certs/server.pem", "-----BEGIN PRIVATE KEY-----")
    _write(tmp_path, "src/app.py")
    paths = {f.path for f in FileWalker().walk(str(tmp_path))}
    assert paths == {".env.example", "src/app.py"}
    assert is_secret_file("id_rsa") and not is_secret_file("settings.py")


def test_walker_honours_nested_gitignore_and_prunes_dirs(tmp_path) -> None:
    _write(tmp_path, ".gitignore", "logs/\n")
    _write(tmp_path, "logs/run.py")
    _write(tmp_path, "pkg/.gitignore", "generated/\n*.tmp.py\n")
    _write(tmp_path, "pkg/generated/out.py")
    _write(tmp_path, "pkg/scratch.tmp.py")
    _write(tmp_path, "pkg/core.py")
    _write(tmp_path, "other/generated/keep.py")  # nested rule must not leak outside pkg/
    paths = {f.path for f in FileWalker().walk(str(tmp_path))}
    assert "pkg/core.py" in paths and "other/generated/keep.py" in paths
    assert not paths & {"logs/run.py", "pkg/generated/out.py", "pkg/scratch.tmp.py"}


def test_walker_sets_language_and_category(tmp_path) -> None:
    _write(tmp_path, "src/app.py")
    _write(tmp_path, "tests/test_app.py")
    _write(tmp_path, "README.md", "# hi")
    _write(tmp_path, "pyproject.toml", "[project]")
    by_path = {f.path: f for f in FileWalker().walk(str(tmp_path))}
    assert by_path["src/app.py"].language == "Python"
    assert by_path["src/app.py"].category == "source"
    assert by_path["tests/test_app.py"].category == "test"
    assert by_path["README.md"].category == "docs"
    assert by_path["pyproject.toml"].category == "build"
    assert classify_file(".github/workflows/ci.yml", "unknown") == "build"


def test_metrics_endpoint_handles_redis_pool_exhaustion_and_missing_client(
    client: TestClient,
    db_session,
    monkeypatch,
) -> None:
    from app.core.redis import RedisPoolExhaustedError

    _, (repo,), headers = _seed_user_with_repos(db_session)
    repo.last_indexed_commit_sha = "c" * 40
    db_session.commit()
    url = f"/api/v1/repositories/{repo.id}/metrics"

    def _exhausted():
        raise RedisPoolExhaustedError("pool exhausted")

    monkeypatch.setattr("app.api.v1.repositories.get_redis", _exhausted)
    resp_exhausted = client.get(url, headers=headers)
    assert resp_exhausted.status_code == 200
    assert resp_exhausted.json()["last_indexed_commit_sha"] == "c" * 40

    monkeypatch.setattr("app.api.v1.repositories.get_redis", lambda: None)
    resp_none = client.get(url, headers=headers)
    assert resp_none.status_code == 200
    assert resp_none.json()["last_indexed_commit_sha"] == "c" * 40


def test_task_search_with_unbound_session_get_bind_returns_none() -> None:
    from types import SimpleNamespace

    class _NoBindSession:
        def get_bind(self, *_args, **_kwargs):
            return None

        def scalar(self, *_args, **_kwargs):
            return 0

        def scalars(self, *_args, **_kwargs):
            return SimpleNamespace(all=lambda: [])

    task_repo = TaskRepository(_NoBindSession())
    items, total = task_repo.list_tasks_for_user(uuid.uuid4(), search="deploy")
    assert items == [] and total == 0
