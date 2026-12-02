"""Tests for SYNC-011: GitHub installation token caching, fallback timings, and ToolExecutor per-tool deadlines."""

from __future__ import annotations

import asyncio
import base64
import logging
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from ai.agent.schemas import AgentToolContext, AgentToolResult
from ai.agent.tool_executor import ToolExecutor
from ai.agent.tool_registry import ToolRegistry, create_default_registry
from ai.agent.tools.read_file_range import run_read_file_range
from ai.llm.schemas import LLMToolCall
from app.core.config import get_settings
from app.integrations.github.cache import SourceRevisionCache
from app.integrations.github.client import GitHubAPIError, GitHubClient
from app.integrations.github.source_service import GitHubSourceService
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.user import User
from app.services.source_resolver import SourceResolver
from sqlalchemy.orm import Session


@pytest.fixture(autouse=True)
def _reset_token_cache():
    GitHubClient.clear_installation_token_cache()
    yield
    GitHubClient.clear_installation_token_cache()


@pytest.mark.asyncio
async def test_installation_token_is_cached_and_single_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_APP_ID", "12345")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", "test-pem-key-A")
    get_settings.cache_clear()

    # Disable Redis connection attempts in unit test
    monkeypatch.setattr(
        "app.core.redis.get_redis_async",
        AsyncMock(side_effect=RuntimeError("no redis")),
    )
    monkeypatch.setattr("jwt.encode", lambda payload, key, algorithm="RS256": "fake.jwt.token")

    post_calls = 0

    async def _fake_post(url: str, *, headers: dict, timeout: float):
        nonlocal post_calls
        post_calls += 1
        await asyncio.sleep(0.02)
        resp = MagicMock()
        resp.status_code = 201
        resp.json.return_value = {"token": f"ghs_minted_{post_calls}"}
        return resp

    fake_http = MagicMock()
    fake_http.post = _fake_post
    monkeypatch.setattr("app.integrations.github.client.get_shared_http_client", lambda: fake_http)

    # Concurrent single-flight callers mint only 1 token
    tokens = await asyncio.gather(
        GitHubClient.get_installation_token("inst-1"),
        GitHubClient.get_installation_token("inst-1"),
        GitHubClient.get_installation_token("inst-1"),
    )
    assert tokens == ["ghs_minted_1", "ghs_minted_1", "ghs_minted_1"]
    assert post_calls == 1

    # Subsequent sequential call hits memory cache
    t4 = await GitHubClient.get_installation_token("inst-1")
    assert t4 == "ghs_minted_1"
    assert post_calls == 1

    # Rotating private key changes fingerprint -> mints new token
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", "test-pem-key-B")
    get_settings.cache_clear()
    t5 = await GitHubClient.get_installation_token("inst-1")
    assert t5 == "ghs_minted_2"
    assert post_calls == 2

    # Expired TTL triggers re-mint
    mono_now = 1_000_000.0
    monkeypatch.setattr("app.integrations.github.client._now_monotonic", lambda: mono_now)
    t6 = await GitHubClient.get_installation_token("inst-2")
    assert t6 == "ghs_minted_3"
    assert post_calls == 3

    mono_now += 56 * 60  # past 55m TTL
    t7 = await GitHubClient.get_installation_token("inst-2")
    assert t7 == "ghs_minted_4"
    assert post_calls == 4

    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_installation_token_optional_redis_cache_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_APP_ID", "99999")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", "test-pem-redis")
    get_settings.cache_clear()

    fake_redis_store: dict[str, str] = {}

    class _AsyncFakeRedis:
        async def get(self, key: str):
            return fake_redis_store.get(key)

        async def set(self, key: str, value: str, ex: int | None = None):
            fake_redis_store[key] = value
            return True

    fake_redis = _AsyncFakeRedis()
    monkeypatch.setattr("app.core.redis.get_redis_async", AsyncMock(return_value=fake_redis))
    monkeypatch.setattr("jwt.encode", lambda payload, key, algorithm="RS256": "fake.jwt.redis")

    post_calls = 0

    async def _fake_post(url: str, *, headers: dict, timeout: float):
        nonlocal post_calls
        post_calls += 1
        resp = MagicMock()
        resp.status_code = 201
        resp.json.return_value = {"token": "fake_redis_token"}
        return resp

    fake_http = MagicMock()
    fake_http.post = _fake_post
    monkeypatch.setattr("app.integrations.github.client.get_shared_http_client", lambda: fake_http)

    # First call mints and stores in both memory and Redis
    t1 = await GitHubClient.get_installation_token("inst-redis")
    assert t1 == "fake_redis_token"
    assert post_calls == 1
    assert len(fake_redis_store) == 1

    # Clearing in-memory cache still hits Redis without minting over HTTP
    GitHubClient.clear_installation_token_cache("inst-redis")
    t2 = await GitHubClient.get_installation_token("inst-redis")
    assert t2 == "fake_redis_token"
    assert post_calls == 1

    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_sha_short_circuit_and_no_duplicate_candidate_calls(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    user = User(
        id=uuid4(),
        github_id=f"gh-{uuid4().hex[:8]}",
        login=f"shauser-{uuid4().hex[:6]}",
        email="sha@example.com",
    )
    db_session.add(user)
    db_session.flush()
    inst = GitHubInstallation(
        id=uuid4(),
        user_id=user.id,
        installation_id="inst-sha-1",
        account_login=user.login,
        permissions={"contents": "read"},
    )
    db_session.add(inst)
    db_session.flush()
    repo = Repository(
        id=uuid4(),
        user_id=user.id,
        installation_id=inst.id,
        github_repo_id=f"r-{uuid4().hex[:8]}",
        owner=user.login,
        name="my-react-app",
        default_branch="main",
        sync_status=SyncStatus.SYNCED,
        last_indexed_commit_sha="d" * 40,
    )
    db_session.add(repo)
    db_session.commit()

    monkeypatch.setenv("GITHUB_APP_ID", "777")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", "pem-sha-test")
    get_settings.cache_clear()
    monkeypatch.setattr(
        "app.core.redis.get_redis_async",
        AsyncMock(side_effect=RuntimeError("no redis")),
    )
    monkeypatch.setattr("jwt.encode", lambda payload, key, algorithm="RS256": "jwt")

    token_posts = 0

    async def _fake_post(url: str, *, headers: dict, timeout: float):
        nonlocal token_posts
        token_posts += 1
        resp = MagicMock()
        resp.status_code = 201
        resp.json.return_value = {"token": "fake_shared_tok"}
        return resp

    fake_http = MagicMock()
    fake_http.post = _fake_post
    monkeypatch.setattr("app.integrations.github.client.get_shared_http_client", lambda: fake_http)

    branch_mock = AsyncMock(return_value={"commit": {"sha": "f" * 40}})
    ref_mock = AsyncMock(return_value={"object": {"sha": "e" * 40}})
    monkeypatch.setattr("app.integrations.github.source_service.GitHubClient.get_branch", branch_mock)
    monkeypatch.setattr("app.integrations.github.source_service.GitHubClient.get_ref", ref_mock)

    fetched_paths: list[str] = []

    async def _fake_get_file(self_client, owner, repo_name, path, *, ref=None):
        fetched_paths.append(path)
        if path == "src/server/server.js":
            raw = b"const app = require('express')();\n"
            return {
                "type": "file",
                "content": base64.b64encode(raw).decode("ascii"),
                "encoding": "base64",
                "size": len(raw),
                "sha": "1" * 40,
            }
        raise GitHubAPIError("Not Found", status_code=404)

    monkeypatch.setattr("app.integrations.github.source_service.GitHubClient.get_file_content", _fake_get_file)

    # 1. Full 40-char SHA short-circuits get_branch and get_ref completely
    with caplog.at_level(logging.INFO):
        resolver = SourceResolver(db_session, cache=SourceRevisionCache())
        res = await resolver.read(
            repo.id,
            "my-react-app/src/server/server.js",
            user_id=user.id,
        )
    assert res.ok is True
    assert res.provenance == "github_fallback"
    assert branch_mock.await_count == 0
    assert ref_mock.await_count == 0
    # Only 2 paths tried inside 1 service.get_file_content call (no redundant outer retry)
    assert fetched_paths == ["my-react-app/src/server/server.js", "src/server/server.js"]
    assert token_posts == 1

    # Structured timing log emitted
    timing_records = [r for r in caplog.records if r.msg == "github_source_file_content_timing"]
    assert len(timing_records) == 1
    assert hasattr(timing_records[0], "token_ms")
    assert hasattr(timing_records[0], "ref_resolve_ms")
    assert hasattr(timing_records[0], "content_fetch_ms")
    assert hasattr(timing_records[0], "total_ms")

    # 2. Multiple agent tool fallback reads share the cached token (still only 1 POST)
    ctx = AgentToolContext(repository_id=repo.id, user_id=user.id, db_session=db_session)
    for idx in range(3):
        tool_res = await run_read_file_range(
            f"call_{idx}",
            {"file_path": "src/server/server.js", "start_line": 1, "end_line": 5},
            ctx,
        )
        assert tool_res.is_error is False
    assert token_posts == 1

    # 3. resolve_commit_sha skips redundant get_ref when get_branch fails with 401
    gh_svc = GitHubSourceService(db_session, cache=SourceRevisionCache())
    client_mock = MagicMock(spec=GitHubClient)
    client_mock.get_branch = AsyncMock(side_effect=GitHubAPIError("Unauthorized", status_code=401))
    client_mock.get_ref = AsyncMock()
    resolved = await gh_svc.resolve_commit_sha(repo, "feature/auth", client_mock)
    assert resolved is None
    assert client_mock.get_ref.await_count == 0

    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_tool_executor_per_tool_deadlines_and_structured_error_statuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_GITHUB_TOOL_TIMEOUT_SECONDS", "12.0")
    get_settings.cache_clear()

    default_registry = create_default_registry()
    default_exec = ToolExecutor(default_registry, default_timeout_seconds=5.0)
    assert default_exec.get_timeout_for_tool("read_file_range") == 12.0
    assert default_exec.get_timeout_for_tool("get_symbol") == 12.0
    assert default_exec.get_timeout_for_tool("search_code") == 5.0
    assert default_exec.get_timeout_for_tool("find_callers") == 5.0

    # Custom per-tool deadlines: read_file_range gets 0.25s while search_code gets 0.04s
    reg = ToolRegistry()

    async def _slow_100ms(call_id, args, ctx):
        await asyncio.sleep(0.10)
        return AgentToolResult(call_id=call_id, tool_name="read_file_range", result={"ok": True})

    async def _crash_handler(call_id, args, ctx):
        raise RuntimeError("boom db")

    reg.register("read_file_range", "read", {}, _slow_100ms)
    reg.register("search_code", "search", {}, _slow_100ms)
    reg.register("find_callers", "callers", {}, _crash_handler)

    executor = ToolExecutor(
        reg,
        default_timeout_seconds=0.04,
        tool_timeouts={"read_file_range": 0.25, "search_code": 0.04, "find_callers": 1.0},
    )
    ctx = AgentToolContext(repository_id=uuid4())

    # read_file_range succeeds within its 0.25s deadline
    ok_res = await executor.execute(LLMToolCall(id="c1", name="read_file_range", arguments={}), ctx)
    assert ok_res.is_error is False
    assert ok_res.result["ok"] is True

    # search_code exceeds 0.04s deadline -> structured status="timeout"
    to_res = await executor.execute(LLMToolCall(id="c2", name="search_code", arguments={}), ctx)
    assert to_res.is_error is True
    assert isinstance(to_res.result, dict)
    assert to_res.result["status"] == "timeout"
    assert to_res.result["timeout_seconds"] == 0.04
    assert to_res.result["execution_time_ms"] >= 0.0
    assert "exceeded" in (to_res.error_message or "")

    # Unexpected exception -> structured status="retrieval_error"
    err_res = await executor.execute(LLMToolCall(id="c3", name="find_callers", arguments={}), ctx)
    assert err_res.is_error is True
    assert isinstance(err_res.result, dict)
    assert err_res.result["status"] == "retrieval_error"
    assert "boom db" in (err_res.error_message or "")

    # Unknown tool -> structured status="unknown_tool"
    unk_res = await executor.execute(LLMToolCall(id="c4", name="nope_tool", arguments={}), ctx)
    assert unk_res.is_error is True
    assert isinstance(unk_res.result, dict)
    assert unk_res.result["status"] == "unknown_tool"

    get_settings.cache_clear()
