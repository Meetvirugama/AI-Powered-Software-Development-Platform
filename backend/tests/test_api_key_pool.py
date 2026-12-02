"""Tests for RedisAPIKeyPool and distributed API key rotation across providers."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from ai.key_pool import RedisAPIKeyPool, key_id_for, parse_retry_after


class FakeAsyncRedis:
    """Minimal async Redis double supporting incr, mget, get, set, setex, and TTL expiry."""

    def __init__(self) -> None:
        self.counters: dict[str, int] = {}
        self.values: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.fail_on_calls = False

    async def incr(self, key: str) -> int:
        if self.fail_on_calls:
            raise ConnectionError("Redis unavailable")
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]

    async def mget(self, keys: list[str]) -> list[str | None]:
        if self.fail_on_calls:
            raise ConnectionError("Redis unavailable")
        return [self.values.get(k) for k in keys]

    async def get(self, key: str) -> str | None:
        if self.fail_on_calls:
            raise ConnectionError("Redis unavailable")
        return self.values.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        if self.fail_on_calls:
            raise ConnectionError("Redis unavailable")
        self.values[key] = value
        if ex is not None:
            self.ttls[key] = ex
        return True

    async def setex(self, key: str, ttl: int, value: str) -> bool:
        return await self.set(key, value, ex=ttl)


class TestRedisAPIKeyPoolCore:
    def test_requires_at_least_one_non_empty_key(self) -> None:
        with pytest.raises(ValueError, match="at least one"):
            RedisAPIKeyPool("gemini", [])
        with pytest.raises(ValueError, match="at least one"):
            RedisAPIKeyPool("gemini", ["  ", ""])

    def test_deduplicates_keys_preserving_order(self) -> None:
        pool = RedisAPIKeyPool("gemini", [" k1 ", "k2", "k1", "k3"])
        assert pool.api_keys == ("k1", "k2", "k3")
        assert pool.total_key_count == 3
        assert pool.healthy_key_count == 3

    @pytest.mark.asyncio
    async def test_shared_redis_round_robin_across_processes(self) -> None:
        redis = FakeAsyncRedis()
        api_pool = RedisAPIKeyPool("gemini", ["key-a", "key-b", "key-c"], redis=redis)
        worker_pool = RedisAPIKeyPool("gemini", ["key-a", "key-b", "key-c"], redis=redis)

        acquired = [
            await api_pool.acquire(),
            await worker_pool.acquire(),
            await api_pool.acquire(),
            await worker_pool.acquire(),
        ]
        assert acquired == ["key-a", "key-b", "key-c", "key-a"]

    @pytest.mark.asyncio
    async def test_never_stores_raw_api_keys_in_redis(self) -> None:
        redis = FakeAsyncRedis()
        secret_key = "AIzaSySuperSecretKeyValue12345"
        pool = RedisAPIKeyPool("gemini", [secret_key, "AIzaSyOtherKey67890"], redis=redis)

        await pool.acquire()
        await pool.mark_rate_limited(secret_key, cooldown_seconds=30.0)
        await pool.mark_invalid(secret_key, ttl_seconds=600)

        all_redis_strings = (
            list(redis.counters.keys())
            + list(redis.values.keys())
            + list(redis.values.values())
        )
        for item in all_redis_strings:
            assert secret_key not in str(item)
            assert "SuperSecret" not in str(item)

        expected_id = key_id_for(secret_key)
        assert f"keypool:gemini:cooldown:{expected_id}" in redis.values
        assert f"keypool:gemini:dead:{expected_id}" in redis.values

    @pytest.mark.asyncio
    async def test_mark_rate_limited_skips_key_across_instances_and_recovers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = 1000.0
        monkeypatch.setattr("ai.key_pool.time.monotonic", lambda: now)
        redis = FakeAsyncRedis()
        pool1 = RedisAPIKeyPool("groq", ["k1", "k2"], redis=redis)
        pool2 = RedisAPIKeyPool("groq", ["k1", "k2"], redis=redis)

        await pool1.mark_rate_limited("k1", cooldown_seconds=10.0)
        assert pool1.healthy_key_count == 1
        assert await pool1.acquire() == "k2"
        assert await pool2.acquire() == "k2"

        # Advance past cooldown and clear Redis cooldown TTL
        now = 1015.0
        redis.values.pop(f"keypool:groq:cooldown:{key_id_for('k1')}", None)
        assert pool1.healthy_key_count == 2
        got = {await pool1.acquire(), await pool1.acquire()}
        assert got == {"k1", "k2"}

    @pytest.mark.asyncio
    async def test_all_keys_cooling_down_returns_key_cleanly(self) -> None:
        redis = FakeAsyncRedis()
        pool = RedisAPIKeyPool("gemini", ["k1", "k2"], redis=redis)
        await pool.mark_rate_limited("k1", cooldown_seconds=60.0)
        await pool.mark_rate_limited("k2", cooldown_seconds=60.0)

        assert pool.healthy_key_count == 0
        assert await pool.acquire() in {"k1", "k2"}
        assert await pool.acquire(exclude={"k1"}) == "k2"

    @pytest.mark.asyncio
    async def test_mark_invalid_skips_dead_key_and_updates_healthy_count(self) -> None:
        redis = FakeAsyncRedis()
        pool1 = RedisAPIKeyPool("gemini", ["k1", "k2"], redis=redis)
        pool2 = RedisAPIKeyPool("gemini", ["k1", "k2"], redis=redis)

        await pool1.mark_invalid("k1", ttl_seconds=3600)
        assert pool1.total_key_count == 2
        assert pool1.healthy_key_count == 1
        assert await pool1.acquire() == "k2"
        assert await pool2.acquire() == "k2"
        assert pool2.healthy_key_count == 1

    @pytest.mark.asyncio
    async def test_redis_outage_falls_back_to_in_memory(self) -> None:
        redis = FakeAsyncRedis()
        redis.fail_on_calls = True
        pool = RedisAPIKeyPool("gemini", ["k1", "k2"], redis=redis)

        first = await pool.acquire()
        second = await pool.acquire()
        assert {first, second} == {"k1", "k2"}

        await pool.mark_rate_limited("k1", cooldown_seconds=60.0)
        assert await pool.acquire() == "k2"

    def test_max_attempts_scales_with_key_count_capped_at_8(self) -> None:
        assert RedisAPIKeyPool("g", ["k1"]).max_attempts(3) == 3
        assert RedisAPIKeyPool("g", ["k1", "k2", "k3", "k4", "k5"]).max_attempts(3) == 5
        assert RedisAPIKeyPool("g", [f"k{i}" for i in range(12)]).max_attempts(3) == 8

    def test_parse_retry_after_handles_valid_invalid_and_mock_headers(self) -> None:
        assert parse_retry_after({"Retry-After": "12"}) == 12.0
        assert parse_retry_after({"retry-after": "2.5"}) == 2.5
        assert parse_retry_after({"Retry-After": "0"}, default=60.0) == 60.0
        assert parse_retry_after({"Retry-After": "abc"}, default=45.0) == 45.0
        assert parse_retry_after(None, default=30.0) == 30.0
        assert parse_retry_after(MagicMock(), default=60.0) == 60.0


class TestGeminiProviderKeyPool:
    @pytest.mark.asyncio
    async def test_429_rotates_immediately_with_zero_sleep(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from unittest.mock import AsyncMock
        import httpx
        from ai.llm.gemini_provider import GeminiProvider
        from ai.llm.schemas import LLMRequest, Message

        sleep_mock = AsyncMock()
        monkeypatch.setattr("ai.llm.gemini_provider.asyncio.sleep", sleep_mock)

        resp_429 = MagicMock(spec=httpx.Response)
        resp_429.status_code = 429
        resp_429.headers = {}
        resp_429.text = "rate limit"

        resp_200 = MagicMock(spec=httpx.Response)
        resp_200.status_code = 200
        resp_200.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "ok"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2},
        }

        used_keys: list[str] = []

        async def _post(url: str, json: Any = None, headers: dict[str, str] | None = None) -> Any:
            used_keys.append((headers or {}).get("x-goog-api-key", ""))
            return resp_429 if len(used_keys) == 1 else resp_200

        mock_client = AsyncMock()
        mock_client.post.side_effect = _post

        redis = FakeAsyncRedis()
        provider = GeminiProvider(api_keys=["key-1", "key-2"], client=mock_client, redis=redis)
        res = await provider.generate(LLMRequest(model="gemini-3.8-flash", messages=[Message(role="user", content="hi")]))

        assert res.content == "ok"
        assert used_keys == ["key-1", "key-2"]
        assert sleep_mock.await_count == 0
        assert f"keypool:gemini:cooldown:{key_id_for('key-1')}" in redis.values

    @pytest.mark.asyncio
    async def test_401_skips_dead_key_and_succeeds_with_healthy_key(self) -> None:
        from unittest.mock import AsyncMock
        import httpx
        from ai.llm.gemini_provider import GeminiProvider
        from ai.llm.schemas import LLMRequest, Message

        resp_401 = MagicMock(spec=httpx.Response)
        resp_401.status_code = 401
        resp_401.text = "invalid key"

        resp_200 = MagicMock(spec=httpx.Response)
        resp_200.status_code = 200
        resp_200.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "recovered"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 1},
        }

        mock_client = AsyncMock()
        mock_client.post.side_effect = [resp_401, resp_200]
        redis = FakeAsyncRedis()
        provider = GeminiProvider(api_keys=["bad-key", "good-key"], client=mock_client, redis=redis)

        res = await provider.generate(LLMRequest(model="gemini-3.8-flash", messages=[Message(role="user", content="hi")]))
        assert res.content == "recovered"
        assert f"keypool:gemini:dead:{key_id_for('bad-key')}" in redis.values

    @pytest.mark.asyncio
    async def test_all_401_raises_authentication_error(self) -> None:
        from unittest.mock import AsyncMock
        import httpx
        from ai.llm.gemini_provider import GeminiProvider
        from ai.llm.schemas import LLMAuthenticationError, LLMRequest, Message

        resp_401 = MagicMock(spec=httpx.Response)
        resp_401.status_code = 401
        resp_401.text = "bad"

        mock_client = AsyncMock()
        mock_client.post.return_value = resp_401
        provider = GeminiProvider(api_keys=["k1", "k2"], client=mock_client)

        with pytest.raises(LLMAuthenticationError):
            await provider.generate(LLMRequest(model="gemini-3.8-flash", messages=[Message(role="user", content="hi")]))
        assert mock_client.post.call_count == 2

    @pytest.mark.asyncio
    async def test_scales_attempts_past_default_3_for_5_keys(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from unittest.mock import AsyncMock
        import httpx
        from ai.llm.gemini_provider import GeminiProvider
        from ai.llm.schemas import LLMRequest, Message

        monkeypatch.setattr("ai.llm.gemini_provider.asyncio.sleep", AsyncMock())
        resp_429 = MagicMock(spec=httpx.Response)
        resp_429.status_code = 429
        resp_429.headers = {}
        resp_429.text = "429"
        resp_200 = MagicMock(spec=httpx.Response)
        resp_200.status_code = 200
        resp_200.json.return_value = {
            "candidates": [{"content": {"parts": [{"text": "fifth-ok"}]}, "finishReason": "STOP"}],
            "usageMetadata": {},
        }

        mock_client = AsyncMock()
        mock_client.post.side_effect = [resp_429, resp_429, resp_429, resp_429, resp_200]
        provider = GeminiProvider(api_keys=["k1", "k2", "k3", "k4", "k5"], client=mock_client)

        res = await provider.generate(LLMRequest(model="gemini-3.8-flash", messages=[Message(role="user", content="hi")]))
        assert res.content == "fifth-ok"
        assert mock_client.post.call_count == 5


class TestGroqProviderKeyPool:
    @pytest.mark.asyncio
    async def test_429_rotates_with_zero_sleep_while_healthy_keys_remain(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import AsyncMock
        import httpx
        from ai.llm.groq_provider import GroqProvider
        from ai.llm.schemas import LLMRequest, Message

        sleep_mock = AsyncMock()
        monkeypatch.setattr("ai.llm.groq_provider.asyncio.sleep", sleep_mock)

        resp_429 = MagicMock(spec=httpx.Response)
        resp_429.status_code = 429
        resp_429.headers = {"retry-after": "4"}
        resp_429.text = "rate limit"

        resp_200 = MagicMock(spec=httpx.Response)
        resp_200.status_code = 200
        resp_200.json.return_value = {
            "choices": [{"message": {"content": "groq-ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3},
        }

        used_auths: list[str] = []

        async def _post(url: str, headers: dict[str, str] | None = None, json: Any = None) -> Any:
            used_auths.append((headers or {}).get("Authorization", ""))
            return resp_429 if len(used_auths) == 1 else resp_200

        mock_client = AsyncMock()
        mock_client.post.side_effect = _post

        redis = FakeAsyncRedis()
        provider = GroqProvider(api_keys=["g-1", "g-2"], client=mock_client, redis=redis)
        res = await provider.generate(LLMRequest(model="openai/gpt-oss-120b", messages=[Message(role="user", content="hi")]))

        assert res.content == "groq-ok"
        assert used_auths == ["Bearer g-1", "Bearer g-2"]
        assert sleep_mock.await_count == 0
        assert f"keypool:groq:cooldown:{key_id_for('g-1')}" in redis.values

    @pytest.mark.asyncio
    async def test_429_sleeps_only_after_all_healthy_keys_exhausted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import AsyncMock
        import httpx
        from ai.llm.groq_provider import GroqProvider
        from ai.llm.schemas import LLMRateLimitError, LLMRequest, Message

        sleep_mock = AsyncMock()
        monkeypatch.setattr("ai.llm.groq_provider.asyncio.sleep", sleep_mock)

        resp_429 = MagicMock(spec=httpx.Response)
        resp_429.status_code = 429
        resp_429.headers = {}
        resp_429.text = "rate limit"

        mock_client = AsyncMock()
        mock_client.post.return_value = resp_429

        provider = GroqProvider(api_keys=["g-1", "g-2"], client=mock_client)
        with pytest.raises(LLMRateLimitError):
            await provider.generate(LLMRequest(model="openai/gpt-oss-120b", messages=[Message(role="user", content="hi")]))

        # Attempt 1 -> 0 sleep; Attempt 2 (last healthy key exhausted) -> 1 sleep before Attempt 3
        assert mock_client.post.call_count == 3
        assert sleep_mock.await_count == 1

    @pytest.mark.asyncio
    async def test_401_skips_dead_key_and_all_403_raises(self) -> None:
        from unittest.mock import AsyncMock
        import httpx
        from ai.llm.groq_provider import GroqProvider
        from ai.llm.schemas import LLMAuthenticationError, LLMRequest, Message

        resp_401 = MagicMock(spec=httpx.Response)
        resp_401.status_code = 401
        resp_401.text = "unauthorized"

        resp_200 = MagicMock(spec=httpx.Response)
        resp_200.status_code = 200
        resp_200.json.return_value = {
            "choices": [{"message": {"content": "groq-recovered"}, "finish_reason": "stop"}],
            "usage": {},
        }

        mock_client = AsyncMock()
        mock_client.post.side_effect = [resp_401, resp_200]
        redis = FakeAsyncRedis()
        provider = GroqProvider(api_keys=["bad", "good"], client=mock_client, redis=redis)

        res = await provider.generate(LLMRequest(model="openai/gpt-oss-120b", messages=[Message(role="user", content="hi")]))
        assert res.content == "groq-recovered"
        assert f"keypool:groq:dead:{key_id_for('bad')}" in redis.values

        resp_403 = MagicMock(spec=httpx.Response)
        resp_403.status_code = 403
        resp_403.text = "forbidden"
        mock_client2 = AsyncMock()
        mock_client2.post.return_value = resp_403
        provider2 = GroqProvider(api_keys=["b1", "b2"], client=mock_client2)
        with pytest.raises(LLMAuthenticationError):
            await provider2.generate(LLMRequest(model="openai/gpt-oss-120b", messages=[Message(role="user", content="hi")]))
        assert mock_client2.post.call_count == 2

    @pytest.mark.asyncio
    async def test_scales_attempts_for_5_keys(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from unittest.mock import AsyncMock
        import httpx
        from ai.llm.groq_provider import GroqProvider
        from ai.llm.schemas import LLMRequest, Message

        monkeypatch.setattr("ai.llm.groq_provider.asyncio.sleep", AsyncMock())
        resp_429 = MagicMock(spec=httpx.Response)
        resp_429.status_code = 429
        resp_429.headers = {}
        resp_429.text = "429"
        resp_200 = MagicMock(spec=httpx.Response)
        resp_200.status_code = 200
        resp_200.json.return_value = {
            "choices": [{"message": {"content": "fifth-groq"}, "finish_reason": "stop"}],
            "usage": {},
        }

        mock_client = AsyncMock()
        mock_client.post.side_effect = [resp_429, resp_429, resp_429, resp_429, resp_200]
        provider = GroqProvider(api_keys=["g1", "g2", "g3", "g4", "g5"], client=mock_client)
        res = await provider.generate(LLMRequest(model="openai/gpt-oss-120b", messages=[Message(role="user", content="hi")]))
        assert res.content == "fifth-groq"
        assert mock_client.post.call_count == 5


class TestGeminiEmbeddingProviderKeyPool:
    @pytest.mark.asyncio
    async def test_429_rotates_with_zero_sleep_while_healthy_keys_remain(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import AsyncMock
        import httpx
        from ai.embeddings.gemini_provider import GeminiEmbeddingProvider

        sleep_mock = AsyncMock()
        monkeypatch.setattr("ai.embeddings.gemini_provider.asyncio.sleep", sleep_mock)

        resp_429 = MagicMock(spec=httpx.Response)
        resp_429.status_code = 429
        resp_429.headers = {}
        resp_429.text = "rate limit"

        resp_200 = MagicMock(spec=httpx.Response)
        resp_200.status_code = 200
        resp_200.json.return_value = {"embeddings": [{"values": [0.1] * 768}]}

        used_keys: list[str] = []

        async def _post(url: str, json: Any = None, headers: dict[str, str] | None = None) -> Any:
            used_keys.append((headers or {}).get("x-goog-api-key", ""))
            return resp_429 if len(used_keys) == 1 else resp_200

        mock_client = AsyncMock()
        mock_client.post.side_effect = _post

        redis = FakeAsyncRedis()
        provider = GeminiEmbeddingProvider(api_keys=["ek-1", "ek-2"], client=mock_client, redis=redis)
        vecs = await provider.embed_documents(["hello"])

        assert len(vecs) == 1
        assert used_keys == ["ek-1", "ek-2"]
        assert sleep_mock.await_count == 0
        assert f"keypool:gemini_embeddings:cooldown:{key_id_for('ek-1')}" in redis.values

    @pytest.mark.asyncio
    async def test_401_skips_dead_key_and_all_401_raises(self) -> None:
        from unittest.mock import AsyncMock
        import httpx
        from ai.embeddings.client import AuthenticationError
        from ai.embeddings.gemini_provider import GeminiEmbeddingProvider

        resp_401 = MagicMock(spec=httpx.Response)
        resp_401.status_code = 401
        resp_401.text = "bad"
        resp_200 = MagicMock(spec=httpx.Response)
        resp_200.status_code = 200
        resp_200.json.return_value = {"embeddings": [{"values": [0.2] * 768}]}

        mock_client = AsyncMock()
        mock_client.post.side_effect = [resp_401, resp_200]
        redis = FakeAsyncRedis()
        provider = GeminiEmbeddingProvider(api_keys=["bad-ek", "good-ek"], client=mock_client, redis=redis)

        vecs = await provider.embed_documents(["hello"])
        assert len(vecs) == 1
        assert f"keypool:gemini_embeddings:dead:{key_id_for('bad-ek')}" in redis.values

        mock_client2 = AsyncMock()
        mock_client2.post.return_value = resp_401
        provider2 = GeminiEmbeddingProvider(api_keys=["b1", "b2"], client=mock_client2)
        with pytest.raises(AuthenticationError):
            await provider2.embed_documents(["hello"])
        assert mock_client2.post.call_count == 2

    @pytest.mark.asyncio
    async def test_scales_attempts_past_default_3_for_5_keys(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import AsyncMock
        import httpx
        from ai.embeddings.gemini_provider import GeminiEmbeddingProvider

        monkeypatch.setattr("ai.embeddings.gemini_provider.asyncio.sleep", AsyncMock())
        resp_429 = MagicMock(spec=httpx.Response)
        resp_429.status_code = 429
        resp_429.headers = {}
        resp_429.text = "429"
        resp_200 = MagicMock(spec=httpx.Response)
        resp_200.status_code = 200
        resp_200.json.return_value = {"embeddings": [{"values": [0.3] * 768}]}

        mock_client = AsyncMock()
        mock_client.post.side_effect = [resp_429, resp_429, resp_429, resp_429, resp_200]
        provider = GeminiEmbeddingProvider.v2(api_keys=["e1", "e2", "e3", "e4", "e5"], client=mock_client)

        vecs = await provider.embed_documents(["hello"])
        assert len(vecs) == 1
        assert mock_client.post.call_count == 5


class TestLifespanAndSyncWorkerKeyPoolWiring:
    def test_lifespan_init_llm_gateway_passes_async_redis_to_providers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi import FastAPI
        from app.core import lifespan as lifespan_mod

        fake_redis = FakeAsyncRedis()
        monkeypatch.setattr("app.core.redis.get_async_redis_client", lambda: fake_redis)
        monkeypatch.setattr(lifespan_mod.settings, "ai_primary_provider", "gemini", raising=False)
        monkeypatch.setattr(lifespan_mod.settings, "ai_fallback_provider", "groq", raising=False)
        monkeypatch.setattr(type(lifespan_mod.settings), "all_gemini_keys", property(lambda _self: ["g1", "g2"]))
        monkeypatch.setattr(type(lifespan_mod.settings), "all_groq_keys", property(lambda _self: ["q1", "q2"]))

        app = FastAPI()
        app.state.service_readiness = {}
        ok = lifespan_mod.init_llm_gateway(app)
        assert ok is True
        assert app.state.llm_gateway.provider._key_pool._redis is fake_redis
        assert app.state.llm_gateway.fallback_provider._key_pool._redis is fake_redis

    def test_lifespan_init_rag_pipeline_passes_async_redis_to_embedding_provider(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fastapi import FastAPI
        from app.core import lifespan as lifespan_mod

        fake_redis = FakeAsyncRedis()
        monkeypatch.setattr("app.core.redis.get_async_redis_client", lambda: fake_redis)
        monkeypatch.setattr(type(lifespan_mod.settings), "all_gemini_keys", property(lambda _self: ["e1", "e2"]))
        monkeypatch.setattr(lifespan_mod.settings, "embedding_dimensions", 768, raising=False)
        monkeypatch.setattr(lifespan_mod.settings, "app_env", "development", raising=False)
        monkeypatch.setattr(lifespan_mod.settings, "retrieval_cache_enabled", False, raising=False)

        app = FastAPI()
        app.state.service_readiness = {}
        app.state.llm_gateway = MagicMock()
        ok = lifespan_mod.init_rag_pipeline(app)
        assert ok is True
        assert app.state.embedding_service.provider._key_pool._redis is fake_redis

    @pytest.mark.asyncio
    async def test_sync_worker_wires_redis_and_scales_embedding_rpm(
        self, db_session: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import AsyncMock
        from uuid import uuid4
        from app.models.github_installation import GitHubInstallation
        from app.models.repository import Repository, SyncStatus
        from app.models.sync_job import SyncJob, SyncJobStatus
        from app.services import sync_worker as sw

        repo_id, job_id, user_id, inst_id = uuid4(), uuid4(), uuid4(), uuid4()
        db_session.add(GitHubInstallation(id=inst_id, user_id=user_id, installation_id="123", account_login="owner"))
        db_session.add(
            Repository(
                id=repo_id,
                user_id=user_id,
                installation_id=inst_id,
                github_repo_id="gh-999",
                owner="owner",
                name="repo",
                default_branch="main",
                sync_status=SyncStatus.NOT_SYNCED,
            )
        )
        db_session.add(SyncJob(id=job_id, repository_id=repo_id, user_id=user_id, status=SyncJobStatus.QUEUED))
        db_session.commit()

        monkeypatch.setattr(sw, "SessionLocal", lambda: db_session)
        monkeypatch.setattr(db_session, "close", lambda: None)

        mock_github = MagicMock()
        mock_github.clone_repository = AsyncMock(return_value="abc123")
        mock_walker = MagicMock()
        mock_walker.walk.return_value = []
        monkeypatch.setattr(sw, "FileWalker", lambda: mock_walker)

        fake_redis = FakeAsyncRedis()
        monkeypatch.setattr(sw, "get_redis_async", AsyncMock(return_value=fake_redis))
        real_settings = sw.get_settings()
        monkeypatch.setattr(type(real_settings), "all_gemini_keys", property(lambda _self: ["k1", "k2", "k3"]))
        monkeypatch.setattr(real_settings, "embedding_max_requests_per_minute", 120, raising=False)

        captured_provider_kwargs: dict[str, Any] = {}
        captured_limiter_kwargs: dict[str, Any] = {}

        class SpyEmbeddingProvider:
            def __init__(self, **kwargs: Any) -> None:
                captured_provider_kwargs.update(kwargs)

        class SpyRateLimiter:
            def __init__(self, **kwargs: Any) -> None:
                captured_limiter_kwargs.update(kwargs)

        mock_emb_service = MagicMock()
        mock_emb_service.aclose = AsyncMock()
        monkeypatch.setattr(sw, "GeminiEmbeddingProvider", SpyEmbeddingProvider)
        monkeypatch.setattr(sw, "DistributedEmbeddingRateLimiter", SpyRateLimiter)
        monkeypatch.setattr(sw, "CachedEmbeddingService", lambda **kw: mock_emb_service)
        mock_indexer = MagicMock()
        mock_indexer.sync = AsyncMock(return_value={"indexed": 0, "skipped": 0, "reconciled_removed": 0})
        monkeypatch.setattr(sw, "IncrementalIndexer", lambda **kw: mock_indexer)

        await sw.process_sync_job(
            job_id=job_id,
            repository_id=repo_id,
            user_id=user_id,
            github_service=mock_github,
            redis_client=fake_redis,
        )

        assert captured_provider_kwargs.get("redis") is fake_redis
        assert captured_provider_kwargs.get("max_retries") == int(getattr(real_settings, "embedding_max_retries", 4))
        assert captured_limiter_kwargs.get("max_requests_per_minute") == 360
