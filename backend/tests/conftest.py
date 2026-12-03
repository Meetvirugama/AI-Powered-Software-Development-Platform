"""Shared pytest fixtures and test configuration for the backend.

Provides:
- Test database engine and session (supporting PostgreSQL via TEST_DATABASE_URL or SQLite test.db)
- Synchronous and asynchronous HTTP test clients (httpx)
- Mock GitHub API fixture using `responses`
- Mock Redis fixture
- FastAPI dependency overrides
"""

from __future__ import annotations

import os
import signal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, AsyncGenerator, Generator
import pytest

if not hasattr(signal, "SIGKILL"):
    signal.SIGKILL = getattr(signal, "SIGTERM", 9)

from fastapi.testclient import TestClient
import httpx
try:
    import responses
except ImportError:
    responses = None  # type: ignore
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session, sessionmaker

try:
    from pgvector.sqlalchemy import Vector
except ImportError:
    Vector = None  # type: ignore

try:
    try:
        from tests.mocks.github import register_github_mocks
    except ImportError:
        from backend.tests.mocks.github import register_github_mocks
except (ImportError, ModuleNotFoundError):
    register_github_mocks = None  # type: ignore

# Determine test database URL before importing database module
_RAW_TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "").strip()
if not _RAW_TEST_DATABASE_URL:
    # Keep the default database private to this process, including during app imports.
    _test_database_dir = TemporaryDirectory(prefix="platform-pytest-")
    _RAW_TEST_DATABASE_URL = f"sqlite:///{Path(_test_database_dir.name) / 'test.db'}"
if _RAW_TEST_DATABASE_URL.startswith("postgres://"):
    TEST_DATABASE_URL = "postgresql+psycopg://" + _RAW_TEST_DATABASE_URL[len("postgres://"):]
elif _RAW_TEST_DATABASE_URL.startswith("postgresql://") and not _RAW_TEST_DATABASE_URL.startswith("postgresql+"):
    TEST_DATABASE_URL = "postgresql+psycopg://" + _RAW_TEST_DATABASE_URL[len("postgresql://"):]
else:
    TEST_DATABASE_URL = _RAW_TEST_DATABASE_URL
if "DATABASE_URL" not in os.environ:
    os.environ["DATABASE_URL"] = TEST_DATABASE_URL

# Disable background workers, rate limiting, and set safe non-production defaults during tests so they
# don't interfere with test isolation or trigger real network/DB calls.
os.environ.setdefault("APP_ENV", "testing")
os.environ.setdefault("ENVIRONMENT", "testing")
os.environ.setdefault("COOKIE_SECURE", "false")
os.environ.setdefault("JWT_SECRET", "test-jwt-secret-key-at-least-32-chars")
os.environ.setdefault("GITHUB_WEBHOOK_SECRET", "test-github-webhook-secret")
os.environ.setdefault("DISABLE_EMBEDDED_WEBHOOK_WORKER", "true")
os.environ.setdefault("RUN_STARTUP_RECONCILIATION", "false")
os.environ.setdefault("RATE_LIMIT_ENABLED", "false")
os.environ["ENABLE_DEV_LOGIN"] = "false"

# Enforce Groq-only + Jina-only env defaults during test bootstrap so any local
# untracked .env file with legacy provider settings cannot break test collection.
os.environ["AI_PRIMARY_PROVIDER"] = "groq"
os.environ["AI_FALLBACK_PROVIDER"] = ""
os.environ["GROQ_CHAT_MODEL"] = "openai/gpt-oss-120b"
os.environ["AGENT_PRIMARY_PROVIDER"] = "groq"
os.environ["AGENT_MODEL"] = "openai/gpt-oss-120b"
os.environ["AGENT_FALLBACK_ENABLED"] = "false"
os.environ["AGENT_FALLBACK_PROVIDER"] = ""
os.environ["AI_EMBEDDING_PROVIDER"] = "jina"
os.environ["JINA_EMBEDDING_MODEL"] = "jina-embeddings-v2-base-code"
os.environ["EMBEDDING_DIMENSIONS"] = "768"
os.environ["EMBEDDING_PROFILE_VERSION"] = "jina-code-v1"
os.environ["EMBEDDING_DOCUMENT_TASK_TYPE"] = "retrieval.passage"
os.environ["EMBEDDING_QUERY_TASK_TYPE"] = "retrieval.query"
if not os.environ.get("GROQ_API_KEY") and not os.environ.get("GROQ_API_KEYS"):
    os.environ["GROQ_API_KEY"] = "gsk_test_dummy_key_for_unit_tests"
if not os.environ.get("JINA_API_KEY") and not os.environ.get("JINA_API_KEYS"):
    os.environ["JINA_API_KEY"] = "jina_test_dummy_key_for_unit_tests"

from app.core.config import get_settings
from app.core.database import Base, get_db
from app.main import app
from app import models as _app_models  # noqa: F401 — ensure all ORM models (including PullRequest) are registered on Base.metadata

# Configure SQLite compatibility for PostgreSQL-specific types if using SQLite
@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):
    return "JSON"


if Vector is not None:
    @compiles(Vector, "sqlite")
    def _compile_vector_sqlite(type_, compiler, **kw):
        return "TEXT"


class FakeRedis:
    """In-memory Redis fake for fast, isolated test execution."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.blocklisted: set[str] = set()

    def get(self, key: str) -> str | None:
        return self.store.get(key)

    def set(self, key: str, value: str, *args, **kwargs) -> bool:
        if kwargs.get("nx", False) and key in self.store:
            return False
        self.store[key] = str(value)
        return True

    def setex(self, key: str, time: int, value: str) -> bool:
        self.store[key] = str(value)
        self.blocklisted.add(key)
        return True

    def exists(self, key: str) -> int:
        return int(key in self.store or key in self.blocklisted)

    def incr(self, key: str, amount: int = 1) -> int:
        val = int(self.store.get(key, 0)) + amount
        self.store[key] = str(val)
        return val

    def expire(self, key: str, time: int, *args, **kwargs) -> bool:
        return True

    def pipeline(self):
        fake = self

        class _FakePipeline:
            def __init__(self):
                self.cmds = []

            def incr(self, k, amount=1):
                self.cmds.append(("incr", k, amount))
                return self

            def expire(self, k, t, **kwargs):
                self.cmds.append(("expire", k, t))
                return self

            def execute(self):
                res = []
                for op, *args in self.cmds:
                    if op == "incr":
                        res.append(fake.incr(args[0], args[1]))
                    elif op == "expire":
                        res.append(True)
                return res

        return _FakePipeline()

    def rpush(self, *_: object) -> int:
        return 1

    def delete(self, key: str) -> int:
        existed = key in self.store
        self.store.pop(key, None)
        self.blocklisted.discard(key)
        return int(existed)

    def getdel(self, key: str) -> str | None:
        val = self.store.pop(key, None)
        self.blocklisted.discard(key)
        return val

    def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> Any:
        if numkeys >= 1 and keys_and_args:
            key = keys_and_args[0]
            val = self.store.pop(key, None)
            self.blocklisted.discard(key)
            return val
        return None

    def ping(self) -> bool:
        return True


@pytest.fixture(scope="session")
def test_engine():
    """Create a single database engine for the test session."""
    is_sqlite = TEST_DATABASE_URL.startswith("sqlite")
    connect_args = {"check_same_thread": False, "timeout": 60} if is_sqlite else {}

    engine = create_engine(
        TEST_DATABASE_URL,
        connect_args=connect_args,
        pool_pre_ping=True,
    )

    # Filter out postgresql-specific indexes if creating on SQLite
    if is_sqlite:
        for table in Base.metadata.tables.values():
            indexes_to_remove = [
                idx
                for idx in table.indexes
                if any(
                    "to_tsvector" in str(getattr(expr, "text", expr))
                    or idx.dialect_options.get("postgresql", {}).get("using") in ("hnsw", "gin")
                    for expr in idx.expressions
                )
            ]
            for idx in indexes_to_remove:
                table.indexes.remove(idx)

    if not is_sqlite:
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))

    owns_schema = not inspect(engine).get_table_names()
    Base.metadata.create_all(bind=engine)
    yield engine
    # A migrated database owns its tables, enum types and Alembic revision.
    if owns_schema:
        Base.metadata.drop_all(bind=engine, checkfirst=True)
    engine.dispose()


@pytest.fixture
def db_session(test_engine) -> Generator[Session, None, None]:
    """Provide an isolated database session per test with automatic rollback."""
    connection = test_engine.connect()
    transaction = connection.begin()
    test_session_maker = sessionmaker(autocommit=False, autoflush=False, bind=connection)
    session = test_session_maker()

    yield session

    session.close()
    if transaction.is_active:
        transaction.rollback()
    connection.close()


@pytest.fixture
def fake_redis(monkeypatch) -> FakeRedis:
    """Mock Redis client for tests."""
    mock = FakeRedis()
    monkeypatch.setattr("app.core.redis.get_redis", lambda: mock)
    monkeypatch.setattr("app.core.auth.get_redis", lambda: mock)
    try:
        monkeypatch.setattr("app.api.v1.auth.get_redis", lambda: mock)
    except AttributeError:
        pass
    try:
        monkeypatch.setattr("app.api.v1.repositories.get_redis", lambda: mock)
    except AttributeError:
        pass
    return mock


@pytest.fixture
def mock_github() -> Generator[Any, None, None]:
    """Mock external GitHub API calls using the responses library."""
    if responses is None:
        pytest.skip("responses library not installed")
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        register_github_mocks(rsps)
        yield rsps


@pytest.fixture
def client(db_session: Session, fake_redis: FakeRedis) -> Generator[TestClient, None, None]:
    """Synchronous test client configured with database overrides and fake Redis."""
    app.dependency_overrides[get_db] = lambda: db_session
    with TestClient(app, base_url="http://testserver", raise_server_exceptions=False) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
async def async_client(db_session: Session, fake_redis: FakeRedis) -> AsyncGenerator[httpx.AsyncClient, None]:
    """Asynchronous httpx test client for testing async FastAPI endpoints."""
    app.dependency_overrides[get_db] = lambda: db_session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
def test_user(db_session: Session) -> object:
    """Create and persist a test User record in the database."""
    import uuid
    from app.models.user import User

    user = User(
        id=uuid.uuid4(),
        github_id="gh-12345",
        login="test_dev_user",
        email="test_dev@example.com",
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


@pytest.fixture
def auth_headers(test_user, monkeypatch, request) -> dict[str, str]:
    """Generate valid Bearer auth headers for the test_user."""
    monkeypatch.setenv("JWT_SECRET", "test-secret-key-12345")
    get_settings.cache_clear()
    request.addfinalizer(get_settings.cache_clear)
    from app.core.security import create_access_token

    token, _ = create_access_token(user_id=str(test_user.id))
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def vcr_llm_cassette():
    """Return deterministic pre-recorded VCRLLMCassette fixture in replay mode (Issue 3)."""
    from tests.fixtures.vcr_llm_cassette import VCRLLMCassette
    cassette_path = Path(__file__).resolve().parent / "fixtures" / "cassettes" / "platform_llm_vcr.json"
    return VCRLLMCassette(cassette_path=cassette_path, mode="replay")


@pytest.fixture
def task_git():
    import subprocess

    def git(root, *args):
        return subprocess.run(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
             "-C", str(root), *args],
            check=True, capture_output=True, text=True, timeout=10,
        ).stdout.strip()

    return git


@pytest.fixture
def local_task_repository(tmp_path, monkeypatch, task_git):
    """Use real Git objects while replacing authenticated GitHub checkout."""
    from app.services.git_branch import GitBranchService
    from sandbox.workspace_manager import WorkspaceManager

    source = tmp_path / "task-source"
    source.mkdir()
    task_git(source, "init", "-b", "main")
    task_git(source, "commit", "--allow-empty", "-m", "Task base")

    async def fixture_token(self, repository):
        return "fixture-token"

    def checkout(self, workspace, url, revision, branch, token):
        task_git(tmp_path, "clone", "--no-local", str(source), str(workspace))
        task_git(workspace, "checkout", "-b", branch, revision)

    monkeypatch.setattr(GitBranchService, "get_installation_token_for_repo", fixture_token)
    monkeypatch.setattr(WorkspaceManager, "_checkout_repository_revision", checkout)
    return source


@pytest.fixture
def local_task_base_revision(local_task_repository, task_git):
    return task_git(local_task_repository, "rev-parse", "HEAD")


@pytest.fixture
def local_task_publication(local_task_repository, task_git, monkeypatch):
    """Push to the local fixture repository and stub the GitHub Draft PR response."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.git_branch import GitBranchService
    from sandbox.workspace_manager import WorkspaceManager

    push = WorkspaceManager.push_task_branch

    def local_push(self, request):
        return push(self, request.model_copy(update={
            "remote_url": str(local_task_repository),
            "installation_token": None,
        }))

    async def create_pull_request(*, owner, repo, head, base, draft, **kwargs):
        return {
            "number": 7,
            "html_url": f"https://github.com/{owner}/{repo}/pull/7",
            "draft": draft,
            "head": {"ref": head, "sha": task_git(local_task_repository, "rev-parse", head)},
            "base": {"ref": base},
        }

    client = SimpleNamespace(
        list_pull_requests=AsyncMock(return_value=[]),
        create_pull_request=AsyncMock(side_effect=create_pull_request),
    )
    monkeypatch.setattr(WorkspaceManager, "push_task_branch", local_push)
    monkeypatch.setattr(GitBranchService, "_get_client_for_repo", AsyncMock(return_value=client))


@pytest.fixture
def record_verified_commit(task_git):
    """Persist a fixture commit and its matching verification evidence."""
    def record(manager, task_repo, task, *, include_diff_hash=True):
        task_id = str(task.id)
        workspace = manager.get_workspace_path(task_id)
        task_git(workspace, "add", "--all")
        task_git(workspace, "commit", "--allow-empty", "-m", "Verified change")
        revision = task_git(workspace, "rev-parse", "HEAD")
        diff_hash = manager.compute_verification_diff_hash(task_id, record_baseline=include_diff_hash)
        task_repo.record_verification_result(
            task_id=task.id,
            repository_id=task.repository_id,
            verified_revision=revision,
            status="PASSED",
            checks=[{
                "name": "tests",
                "status": "PASSED",
                "details": {"target_revision": f"diff-sha256:{diff_hash}"},
            }],
            blocking_findings=[],
            diff_hash=diff_hash if include_diff_hash else None,
        )
        return revision

    return record


@pytest.fixture(autouse=True, scope="session")
def _fast_fail_unavailable_local_redis_on_win32():
    """Avoid Windows 2-second-per-attempt TCP SYN refusal delays when local Redis (6379) is down.

    Preserves exact ``ConnectionError`` semantics while matching Linux instant ECONNREFUSED speed.
    """
    import socket
    import sys

    if sys.platform != "win32":
        yield
        return

    try:
        with socket.create_connection(("127.0.0.1", 6379), timeout=0.05):
            redis_running = True
    except OSError:
        redis_running = False

    if redis_running:
        yield
        return

    import redis.asyncio.connection as aioredis_conn
    import redis.connection as sync_redis_conn

    orig_sync_connect = sync_redis_conn.Connection._connect
    orig_async_connect = aioredis_conn.Connection._connect
    local_hosts = {"localhost", "127.0.0.1", "::1"}

    def _fast_sync_connect(self):
        if getattr(self, "host", None) in local_hosts and int(getattr(self, "port", 0) or 0) == 6379:
            raise OSError(10061, "No connection could be made because the target machine actively refused it")
        return orig_sync_connect(self)

    async def _fast_async_connect(self):
        if getattr(self, "host", None) in local_hosts and int(getattr(self, "port", 0) or 0) == 6379:
            raise OSError(10061, "No connection could be made because the target machine actively refused it")
        return await orig_async_connect(self)

    sync_redis_conn.Connection._connect = _fast_sync_connect
    aioredis_conn.Connection._connect = _fast_async_connect
    try:
        yield
    finally:
        sync_redis_conn.Connection._connect = orig_sync_connect
        aioredis_conn.Connection._connect = orig_async_connect
