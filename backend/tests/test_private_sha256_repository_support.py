"""Regression tests for connecting, cloning, syncing, and using private & SHA-256 repositories."""

from __future__ import annotations

import base64
import io
import json
import subprocess
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session

from app.api.v1.tasks import _indexed_revision
from app.core.config import Settings, get_settings
from app.integrations.github.base import (
    GitHubRepository,
    ZERO_COMMIT_SHAS,
    is_full_commit_sha,
    normalize_commit_sha,
)
from app.integrations.github.cache import SourceRevisionCache
from app.integrations.github.client import GitHubClient
from app.integrations.github.exceptions import (
    GitHubAuthError,
    GitHubNotFoundError,
    GitHubPermissionDeniedError,
)
from app.integrations.github.service import GitHubService, GitHubSourceService
from app.integrations.github.token_manager import InstallationTokenManager
from app.main import app
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.sync_job import SyncJob, SyncJobStatus
from app.models.user import User
from app.models.webhook_event import GitHubWebhookEvent
from app.repositories.github_installation_repository import GitHubInstallationRepository
from app.schemas.analysis import TestGenerationResult, TestScenario
from app.schemas.workspace import WorkspacePushRequest
from app.services import sync_worker
from app.services.test_execution_verifier import TestExecutionVerifier
from app.services.webhook_handlers import (
    InstallationRepositoriesEventHandler,
    PushEventHandler,
)
from sandbox.workspace_manager import WorkspaceManager

SHA256_HEX = "a1b2c3d4" * 8  # 64 hex chars
SHA256_HEX_UPPER = SHA256_HEX.upper()
SHA1_HEX = "1234abcd" * 5  # 40 hex chars


def test_sha256_helpers_and_repository_column_width() -> None:
    assert is_full_commit_sha(SHA1_HEX) is True
    assert is_full_commit_sha(SHA256_HEX) is True
    assert is_full_commit_sha(SHA256_HEX_UPPER) is True
    assert is_full_commit_sha("a" * 39) is False
    assert is_full_commit_sha("a" * 63) is False
    assert is_full_commit_sha("z" * 64) is False

    assert normalize_commit_sha(f"  {SHA256_HEX_UPPER}  ") == SHA256_HEX
    assert normalize_commit_sha("not-a-sha") is None
    assert ("0" * 40) in ZERO_COMMIT_SHAS
    assert ("0" * 64) in ZERO_COMMIT_SHAS

    assert Repository.__table__.c.active_commit_sha.type.length == 64
    assert Repository.__table__.c.last_indexed_commit_sha.type.length == 64


def test_alembic_migration_q5e6f7a8b9c0_widens_active_commit_sha(tmp_path: Path) -> None:
    import importlib.util
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    import sqlalchemy as sa

    mig_path = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "versions"
        / "q5e6f7a8b9c0_widen_active_commit_sha_for_sha256.py"
    )
    spec = importlib.util.spec_from_file_location("mig_q5", mig_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    db_file = tmp_path / "mig_test.db"
    engine = create_engine(f"sqlite:///{db_file}")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE repositories (id TEXT PRIMARY KEY, active_commit_sha VARCHAR(40))"))

    with engine.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.op = Operations(ctx)
            mod.upgrade()

    cols_after = {c["name"]: c for c in inspect(engine).get_columns("repositories")}
    assert cols_after["active_commit_sha"]["type"].length == 64

    with engine.begin() as conn:
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            mod.op = Operations(ctx)
            mod.downgrade()

    cols_reverted = {c["name"]: c for c in inspect(engine).get_columns("repositories")}
    assert cols_reverted["active_commit_sha"]["type"].length == 40
    engine.dispose()


@pytest.mark.asyncio
async def test_source_service_and_cache_support_sha256_commits() -> None:
    repo = SimpleNamespace(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        installation_id=uuid.uuid4(),
        owner="acme",
        name="sha256-private",
        default_branch="main",
        active_commit_sha=SHA256_HEX,
        last_indexed_commit_sha=SHA256_HEX,
    )
    assert _indexed_revision(repo) == SHA256_HEX
    assert _indexed_revision(SimpleNamespace(active_commit_sha=SHA256_HEX_UPPER, last_indexed_commit_sha=None)) == SHA256_HEX

    push_req = WorkspacePushRequest(task_id="t1", branch_name="agent/task-1", expected_revision=SHA256_HEX_UPPER)
    assert push_req.expected_revision == SHA256_HEX_UPPER

    mock_client = MagicMock(spec=GitHubClient)
    mock_client.get_branch = AsyncMock()
    mock_client.get_ref = AsyncMock()
    svc = GitHubSourceService(MagicMock())

    resolved = await svc.resolve_commit_sha(repo, SHA256_HEX_UPPER, mock_client)
    assert resolved == SHA256_HEX
    mock_client.get_branch.assert_not_awaited()
    mock_client.get_ref.assert_not_awaited()

    fake_redis = MagicMock()
    payload = {"content": "print(1)", "sha": "blob123", "revision": SHA256_HEX, "commit_sha": SHA256_HEX}
    cache = SourceRevisionCache(redis_client=fake_redis)
    cache.set(repo.id, SHA256_HEX, "app.py", payload, commit_sha=SHA256_HEX)
    _, ttl_arg, _ = fake_redis.setex.call_args.args
    assert ttl_arg == 7 * 86400

    fake_redis.get.return_value = json.dumps(payload)
    cache2 = SourceRevisionCache(redis_client=fake_redis)
    before = cache2._memory_expires.get(cache2.build_key(repo.id, SHA256_HEX, "app.py"))
    assert before is None
    got = cache2.get(repo.id, SHA256_HEX, "app.py")
    assert got is not None
    key = cache2.build_key(repo.id, SHA256_HEX, "app.py")
    # 7 days minus 5-min fallback check
    import time as _time
    assert cache2._memory_expires[key] - _time.monotonic() > 6 * 86400


@pytest.mark.asyncio
async def test_push_webhook_handles_sha256_deleted_and_commit_events(
    db_session: Session,
    test_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=test_user.id,
        installation_id="77001",
        account_login=test_user.login,
        permissions={"contents": "read"},
    )
    db_session.add(inst)
    db_session.flush()

    repo = Repository(
        id=uuid.uuid4(),
        user_id=test_user.id,
        installation_id=inst.id,
        github_repo_id="88001",
        owner=test_user.login,
        name="sha256-repo",
        default_branch="main",
        sync_status=SyncStatus.SYNCED,
        auto_sync_enabled=True,
    )
    db_session.add(repo)
    db_session.commit()

    handler = PushEventHandler()
    deleted_event = GitHubWebhookEvent(
        id=uuid.uuid4(),
        delivery_id="deliv-sha256-del",
        event_type="push",
        action="push",
        available_at=datetime.now(timezone.utc),
        payload={
            "repository": {"id": 88001},
            "ref": "refs/heads/main",
            "after": "0" * 64,
        },
    )
    res_del = await handler.handle(deleted_event, db_session)
    assert res_del["status"] == "ignored_deleted_branch"

    fake_sync_redis = MagicMock()
    monkeypatch.setattr("app.services.webhook_handlers.get_redis", lambda: fake_sync_redis)
    push_event = GitHubWebhookEvent(
        id=uuid.uuid4(),
        delivery_id="deliv-sha256-push",
        event_type="push",
        action="push",
        available_at=datetime.now(timezone.utc),
        payload={
            "repository": {"id": 88001},
            "ref": "refs/heads/main",
            "after": SHA256_HEX,
        },
    )
    res_push = await handler.handle(push_event, db_session)
    assert res_push["status"] == "push_sync_queued"
    assert res_push["commit_sha"] == SHA256_HEX
    fake_sync_redis.rpush.assert_called_once()


@pytest.mark.asyncio
async def test_installation_repositories_webhook_invalidates_discovery_cache(
    db_session: Session,
    test_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=test_user.id,
        installation_id="77002",
        account_login=test_user.login,
        permissions={"contents": "read"},
    )
    db_session.add(inst)
    db_session.commit()

    fake_async_redis = MagicMock()
    fake_async_redis.delete = AsyncMock(return_value=1)
    monkeypatch.setattr(
        "app.services.webhook_handlers.get_redis_async",
        AsyncMock(return_value=fake_async_redis),
    )

    handler = InstallationRepositoriesEventHandler()
    event = GitHubWebhookEvent(
        id=uuid.uuid4(),
        delivery_id="deliv-inst-repos-priv",
        event_type="installation_repositories",
        action="added",
        available_at=datetime.now(timezone.utc),
        payload={
            "action": "added",
            "installation": {"id": 77002},
            "repositories_added": [
                {
                    "id": 99011,
                    "name": "secret-sha256-repo",
                    "full_name": f"{test_user.login}/secret-sha256-repo",
                    "default_branch": "main",
                }
            ],
        },
    )
    res = await handler.handle(event, db_session)
    assert res["status"] == "repositories_added"
    assert res["added_count"] == 1
    fake_async_redis.delete.assert_awaited_once_with(f"github:repos:{test_user.id}:77002")


def test_test_execution_verifier_preserves_64_char_sha256_revision() -> None:
    seen_revisions: list[str] = []

    class _FakeWM:
        command_runner = MagicMock()

        def create_workspace(self, req):
            seen_revisions.append(req.base_revision)
            raise RuntimeError("stop-early")

    verifier = TestExecutionVerifier(workspace_manager=_FakeWM())
    sample = TestGenerationResult(
        detected_framework="pytest",
        proposed_test_path="tests/test_calc.py",
        test_content="def test_add():\n    assert 1 + 1 == 2\n",
        covered_scenarios=[TestScenario(name="Normal add", category="normal", description="Tests 1+1")],
        syntax_valid=True,
        validation_errors=[],
    )
    verifier.verify_generated_test(
        result=sample,
        target_path="calc.py",
        target_source_code="def add(a, b): return a + b",
        repository_id=str(uuid.uuid4()),
        base_revision=SHA256_HEX,
    )
    assert seen_revisions == [SHA256_HEX]


def test_workspace_manager_checkouts_real_sha256_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", "--object-format=sha256", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(origin), "config", "uploadpack.allowAnySHA1InWant", "true"], check=True)
    subprocess.run(["git", "clone", str(origin), str(seed)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.name", "Dev"], check=True)
    subprocess.run(["git", "-C", str(seed), "checkout", "-b", "main"], check=True, capture_output=True)
    (seed / "app.py").write_text("print('sha256')\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "push", "-u", "origin", "main"], check=True, capture_output=True)
    head_sha = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()
    assert len(head_sha) == 64

    wm = WorkspaceManager(base_workspaces_dir=tmp_path / "ws_root")
    ws_path = tmp_path / "ws_root" / "task-checkout"
    ws_path.parent.mkdir(parents=True, exist_ok=True)

    # Redirect https://github.com/acme/sha256.git to our local bare SHA-256 repo in git env
    orig_auth_env = WorkspaceManager._git_https_auth_environment
    monkeypatch.setattr(
        WorkspaceManager,
        "_git_https_auth_environment",
        staticmethod(
            lambda tok: {
                **orig_auth_env(tok),
                "GIT_CONFIG_COUNT": "2",
                "GIT_CONFIG_KEY_1": f"url.file://{origin}.insteadOf",
                "GIT_CONFIG_VALUE_1": "https://github.com/acme/sha256.git",
            }
        ),
    )

    wm._checkout_repository_revision(
        workspace=ws_path,
        url="https://github.com/acme/sha256.git",
        revision=head_sha.upper(),
        branch="agent/task-sha256",
        token="ghs_local_test",
    )
    assert (ws_path / "app.py").read_text(encoding="utf-8") == "print('sha256')\n"
    checked_head = subprocess.check_output(["git", "-C", str(ws_path), "rev-parse", "HEAD"], text=True).strip()
    assert checked_head == head_sha


@pytest.mark.asyncio
async def test_installation_token_manager_fail_open_when_redis_none_or_down() -> None:
    settings = Settings(
        app_env="development",
        github_app_id="12345",
        github_app_private_key="fake-pem",
    )

    # 1. Redis is None -> uses in-memory fallback without crashing
    mgr_no_redis = InstallationTokenManager(None, settings)
    mint_calls = 0

    async def _fake_mint(inst_id: int) -> str:
        nonlocal mint_calls
        mint_calls += 1
        return f"ghs_mem_{mint_calls}"

    mgr_no_redis._mint_token = _fake_mint  # type: ignore[method-assign]
    t1 = await mgr_no_redis.get_token(42)
    t2 = await mgr_no_redis.get_token(42)
    assert t1 == "ghs_mem_1"
    assert t2 == "ghs_mem_1"
    assert mint_calls == 1
    await mgr_no_redis.invalidate(42)
    t3 = await mgr_no_redis.get_token(42)
    assert t3 == "ghs_mem_2"
    assert mint_calls == 2

    # 2. Redis throws errors -> falls back cleanly
    broken_redis = MagicMock()
    broken_redis.get = AsyncMock(side_effect=ConnectionError("redis down"))
    broken_redis.set = AsyncMock(side_effect=ConnectionError("redis down"))
    broken_redis.delete = AsyncMock(side_effect=ConnectionError("redis down"))
    mgr_broken = InstallationTokenManager(broken_redis, settings)
    mgr_broken._mint_token = _fake_mint  # type: ignore[method-assign]
    t4 = await mgr_broken.get_token(99)
    t5 = await mgr_broken.get_token(99)
    assert t4 == "ghs_mem_3"
    assert t5 == "ghs_mem_3"
    await mgr_broken.invalidate(99)


@pytest.mark.asyncio
async def test_github_service_clone_handles_sha256_and_private_repo_auth_and_fallbacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_root = tmp_path / "workspaces"
    ws_root.mkdir(parents=True, exist_ok=True)
    service = GitHubService(redis=None, settings=get_settings(), workspace_root=ws_root)

    parsed = service._parse_repo(
        {
            "id": 5001,
            "owner": {"login": "acme"},
            "name": "priv-sha256",
            "full_name": "acme/priv-sha256",
            "default_branch": None,
            "private": True,
            "html_url": None,
            "clone_url": None,
        }
    )
    assert parsed.private is True
    assert parsed.default_branch == "main"

    # Case 1: 64-char SHA-256 uppercase archive_revision retries once on 401 and succeeds
    calls: list[str] = []

    async def _fake_resolve(_inst_id):
        return "ghs_secret_token_999"

    monkeypatch.setattr(service, "_resolve_token", _fake_resolve)

    zip_calls = 0

    async def _fake_download_retry(*, installation_id, owner, repo, branch, target):
        nonlocal zip_calls
        zip_calls += 1
        calls.append(branch)
        if zip_calls == 1:
            raise GitHubAuthError("HTTP 401")
        target.mkdir(parents=True, exist_ok=True)
        (target / "README.md").write_text("private sha256", encoding="utf-8")

    monkeypatch.setattr(service, "_download_zipball", _fake_download_retry)
    t_dir = ws_root / "repo_sha256_ok"
    res = await service.clone_repository(
        installation_id=123,
        owner="acme",
        repo="priv-sha256",
        branch="main",
        workspace_path=str(t_dir),
        archive_revision=SHA256_HEX_UPPER,
    )
    assert res == str(t_dir.resolve())
    assert calls == [SHA256_HEX, SHA256_HEX]
    assert (t_dir / "README.md").exists()

    # Case 2: archive_revision zipball returns 404 on SHA-256 -> falls back to authenticated git CLI
    monkeypatch.setattr(
        service,
        "_download_zipball",
        AsyncMock(side_effect=GitHubNotFoundError("zipball 404")),
    )
    captured_cmds: list[list[str]] = []
    captured_envs: list[dict[str, str]] = []

    class _FakeOKProc:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def _fake_exec(*cmd, **kwargs):
        captured_cmds.append(list(cmd))
        captured_envs.append(dict(kwargs.get("env") or {}))
        return _FakeOKProc()

    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/git")
    monkeypatch.setattr("asyncio.create_subprocess_exec", _fake_exec)

    t_git_dir = ws_root / "repo_sha256_git_fallback"
    await service.clone_repository(
        installation_id=123,
        owner="acme",
        repo="priv-sha256",
        branch="main",
        workspace_path=str(t_git_dir),
        archive_revision=SHA256_HEX,
    )
    assert any(SHA256_HEX in cmd for cmd in captured_cmds)
    assert any("--object-format=sha256" in cmd for cmd in captured_cmds)
    auth_envs = [e for e in captured_envs if e.get("GIT_CONFIG_KEY_0") == "http.https://github.com/.extraheader"]
    assert auth_envs, "git fetch must pass isolated HTTP extraheader without credential.helper interference"
    expected_basic = base64.b64encode(b"x-access-token:ghs_secret_token_999").decode("ascii")
    assert auth_envs[0]["GIT_CONFIG_VALUE_0"] == f"AUTHORIZATION: basic {expected_basic}"
    assert any("credential.helper=" in cmd for cmd in captured_cmds)


def test_discovery_and_connect_private_repo_fallbacks_and_retries(
    client: TestClient,
    db_session: Session,
    test_user: User,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=test_user.id,
        installation_id="99123",
        account_login=test_user.login,
        permissions={"contents": "read"},
    )
    db_session.add(inst)
    db_session.commit()

    priv_repo = GitHubRepository(
        id=990555,
        owner=test_user.login,
        name="private-sha256-core",
        full_name=f"{test_user.login}/private-sha256-core",
        description="Private SHA-256 repo",
        default_branch="main",
        language="Python",
        private=True,
        html_url=f"https://github.com/{test_user.login}/private-sha256-core",
        clone_url=f"https://github.com/{test_user.login}/private-sha256-core.git",
    )

    class _FakeService:
        def __init__(self) -> None:
            self.list_attempts = 0
            self.get_attempts = 0

        async def list_repositories(self, installation_id: int) -> list[GitHubRepository]:
            self.list_attempts += 1
            if self.list_attempts == 1:
                raise GitHubAuthError("stale cached token")
            return [priv_repo]

        async def get_repository(self, installation_id: int, repo_id: int) -> GitHubRepository:
            self.get_attempts += 1
            # Simulate /repositories/{id} failing with 403/404 for private repo while
            # /installation/repositories exposes it cleanly.
            raise GitHubPermissionDeniedError("Resource not accessible via /repositories/{id}")

    fake_svc = _FakeService()
    prev_service = getattr(app.state, "github_service", None)
    app.state.github_service = fake_svc
    monkeypatch.setattr(
        "app.api.v1.github.get_redis",
        lambda: SimpleNamespace(rpush=lambda *_a, **_k: 1),
    )
    try:
        # 1. Discovery retries after 401 and returns is_private=True
        disc_resp = client.get("/api/v1/github/repositories", headers=auth_headers)
        assert disc_resp.status_code == 200
        items = disc_resp.json()["items"]
        assert len(items) == 1
        assert items[0]["github_repo_id"] == "990555"
        assert items[0]["is_private"] is True
        assert fake_svc.list_attempts == 2

        # 2. Connect falls back to list_repositories and handles whitespace ID cleanly
        conn_resp = client.post(
            "/api/v1/github/repositories/ 990555 /connect",
            headers=auth_headers,
        )
        assert conn_resp.status_code == 201, conn_resp.text
        created_id = uuid.UUID(conn_resp.json()["repository_id"])
        saved_repo = db_session.get(Repository, created_id)
        assert saved_repo is not None
        assert saved_repo.github_repo_id == "990555"
        assert saved_repo.name == "private-sha256-core"

        # 3. Connecting genuinely missing repo maps to 404 (not opaque 502)
        missing_resp = client.post(
            "/api/v1/github/repositories/9999999/connect",
            headers=auth_headers,
        )
        assert missing_resp.status_code == 404
        assert missing_resp.json()["error"]["code"] == "REPOSITORY_NOT_FOUND"
    finally:
        app.state.github_service = prev_service


@pytest.mark.asyncio
async def test_sync_worker_persists_64_char_sha256_commit(
    db_session: Session,
    test_user: User,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=test_user.id,
        installation_id="99124",
        account_login=test_user.login,
        permissions={"contents": "read"},
    )
    db_session.add(inst)
    db_session.flush()

    repo = Repository(
        id=uuid.uuid4(),
        user_id=test_user.id,
        installation_id=inst.id,
        github_repo_id="990556",
        owner=test_user.login,
        name="sha256-sync-repo",
        default_branch="main",
        sync_status=SyncStatus.QUEUED if hasattr(SyncStatus, "QUEUED") else SyncStatus.NOT_SYNCED,
    )
    db_session.add(repo)
    db_session.flush()

    job = SyncJob(
        id=uuid.uuid4(),
        repository_id=repo.id,
        user_id=test_user.id,
        status=SyncJobStatus.QUEUED,
    )
    db_session.add(job)
    db_session.commit()

    monkeypatch.setattr(sync_worker, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(db_session, "close", lambda: None)
    monkeypatch.setattr(sync_worker, "get_redis_async", AsyncMock(return_value=None))

    async def _fake_clone(*, installation_id, owner, repo, branch, workspace_path, archive_revision=None):
        p = Path(workspace_path)
        p.mkdir(parents=True, exist_ok=True)
        (p / "main.py").write_text("def hello():\n    return 'sha256'\n", encoding="utf-8")
        return str(p)

    mock_gh = MagicMock()
    mock_gh.get_branch_head_sha = AsyncMock(return_value=SHA256_HEX_UPPER)
    mock_gh.clone_repository = AsyncMock(side_effect=_fake_clone)

    mock_indexer = MagicMock()
    mock_indexer.sync = AsyncMock(
        return_value={
            "files_scanned": 1,
            "indexed": 0,
            "skipped": 1,
            "removed": 0,
            "errors": 0,
            "symbols_extracted": 0,
            "chunks_created": 0,
            "files_chunked": 0,
        }
    )
    monkeypatch.setattr(sync_worker, "IncrementalIndexer", lambda **kw: mock_indexer)

    ok = await sync_worker.process_sync_job(
        job_id=job.id,
        repository_id=repo.id,
        user_id=test_user.id,
        github_service=mock_gh,
    )
    assert ok is True
    db_session.expire_all()
    refreshed_repo = db_session.get(Repository, repo.id)
    refreshed_job = db_session.get(SyncJob, job.id)
    assert refreshed_repo is not None
    assert refreshed_job is not None
    assert refreshed_repo.sync_status == SyncStatus.SYNCED
    assert refreshed_repo.active_commit_sha == SHA256_HEX
    assert refreshed_repo.last_indexed_commit_sha == SHA256_HEX
    assert refreshed_job.commit_sha == SHA256_HEX
