"""Unit tests for JinaEmbeddingProvider, CachedEmbeddingService cache integration, and centralized factory."""

from __future__ import annotations

import logging
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from ai.embeddings.client import (
    AuthenticationError,
    DimensionMismatchError,
    EmbeddingError,
    InvalidVectorError,
    ProviderUnavailableError,
    RateLimitError,
    l2_normalize_vector,
)
from ai.embeddings.factory import (
    REQUIRED_DOCUMENT_TASK,
    REQUIRED_EMBEDDING_DIMENSIONS,
    REQUIRED_EMBEDDING_MODEL,
    REQUIRED_EMBEDDING_PROVIDER,
    REQUIRED_PROFILE_VERSION,
    REQUIRED_QUERY_TASK,
    create_embedding_provider,
    create_embedding_service,
)
from ai.embeddings.jina_provider import JinaEmbeddingProvider
from ai.embeddings.service import CachedEmbeddingService


def _unit_vec(seed: float = 1.0, dims: int = 768) -> list[float]:
    raw = [seed + (i * 0.001) for i in range(dims)]
    return l2_normalize_vector(raw)


def _jina_200_body(vectors: list[list[float]], *, reverse_order: bool = False) -> dict:
    items = [{"index": idx, "embedding": vec} for idx, vec in enumerate(vectors)]
    if reverse_order:
        items.reverse()
    return {
        "model": "jina-embeddings-v2-base-code",
        "object": "list",
        "usage": {"total_tokens": 12},
        "data": items,
    }


def _mock_resp(
    status_code: int,
    *,
    json_body: dict | None = None,
    headers: dict[str, str] | None = None,
    text: str = "",
) -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.text = text
    resp.json.return_value = json_body if json_body is not None else {}
    return resp


class TestJinaProviderInitializationAndPayloads:
    def test_init_validation_and_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("JINA_API_KEY", raising=False)
        monkeypatch.delenv("JINA_API_KEYS", raising=False)
        with pytest.raises(
            ValueError, match="JinaEmbeddingProvider requires at least one non-empty JINA_API_KEY"
        ):
            JinaEmbeddingProvider(api_keys=[])

        with pytest.raises(DimensionMismatchError):
            JinaEmbeddingProvider(api_keys=["jina_test_123"], dimensions=384)

        provider = JinaEmbeddingProvider(api_keys=["jina_test_123"])
        assert provider.provider_name == "jina"
        assert provider.model_name == "jina-embeddings-v2-base-code"
        assert provider.embedding_dimensions == 768
        assert provider.profile.profile_version == "jina-code-v1"
        assert provider.profile.document_task_type == "retrieval.passage"
        assert provider.profile.query_task_type == "retrieval.query"

    @pytest.mark.asyncio
    async def test_embed_documents_and_query_payloads_and_task_types(self) -> None:
        v_doc_0 = _unit_vec(1.0)
        v_doc_1 = _unit_vec(2.0)
        v_query = _unit_vec(3.0)

        captured_calls: list[dict] = []

        async def fake_post(url: str, *, json: dict, headers: dict, **kwargs):
            captured_calls.append({"url": url, "json": json, "headers": headers})
            if json.get("task") == "retrieval.passage":
                return _mock_resp(
                    200, json_body=_jina_200_body([v_doc_0, v_doc_1], reverse_order=True)
                )
            return _mock_resp(200, json_body=_jina_200_body([v_query]))

        mock_client = AsyncMock()
        mock_client.post.side_effect = fake_post

        provider = JinaEmbeddingProvider(api_keys=["jina_live_secret_123456"], client=mock_client)
        docs = await provider.embed_documents(
            ["def add(a, b): return a + b", "def sub(a, b): return a - b"]
        )
        query = await provider.embed_query("where is addition implemented?")

        assert len(docs) == 2
        assert docs[0] == pytest.approx(v_doc_0, abs=1e-6)
        assert docs[1] == pytest.approx(v_doc_1, abs=1e-6)
        assert query == pytest.approx(v_query, abs=1e-6)
        assert math.isclose(math.sqrt(sum(x * x for x in query)), 1.0, rel_tol=1e-5)

        assert captured_calls[0]["url"] == "https://api.jina.ai/v1/embeddings"
        assert captured_calls[0]["headers"]["Authorization"] == "Bearer jina_live_secret_123456"
        assert captured_calls[0]["json"]["model"] == "jina-embeddings-v2-base-code"
        assert captured_calls[0]["json"]["task"] == "retrieval.passage"
        assert "dimensions" not in captured_calls[0]["json"]
        assert captured_calls[1]["json"]["task"] == "retrieval.query"

    @pytest.mark.asyncio
    async def test_unsupported_task_422_fallback_strips_task_and_latches(self) -> None:
        v1 = _unit_vec(1.5)
        v2 = _unit_vec(2.5)
        payloads_seen: list[dict] = []

        async def fake_post(url: str, *, json: dict, headers: dict, **kwargs):
            payloads_seen.append(dict(json))
            if "task" in json:
                return _mock_resp(
                    422,
                    json_body={
                        "detail": [
                            {
                                "loc": ["body", "task"],
                                "msg": "Extra inputs are not permitted",
                                "type": "extra_forbidden",
                            }
                        ]
                    },
                    text="Extra inputs are not permitted: task",
                )
            return _mock_resp(
                200, json_body=_jina_200_body([v1] if len(json["input"]) == 1 else [v2])
            )

        mock_client = AsyncMock()
        mock_client.post.side_effect = fake_post

        provider = JinaEmbeddingProvider(api_keys=["jina_key_abc123456"], client=mock_client)
        res1 = await provider.embed_documents(["doc one"])
        res2 = await provider.embed_query("query one")

        assert len(res1[0]) == 768
        assert len(res2) == 768
        # Call 1 had task -> 422, call 2 stripped task -> 200, call 3 remembered latch and omitted task directly!
        assert [("task" in p) for p in payloads_seen] == [True, False, False]

    @pytest.mark.asyncio
    async def test_embed_batch_empty_and_multibatch(self) -> None:
        mock_client = AsyncMock()
        provider = JinaEmbeddingProvider(api_keys=["jina_key_abc"], client=mock_client)
        assert await provider.embed_batch([]) == []
        mock_client.post.assert_not_called()

        async def fake_post(url: str, *, json: dict, headers: dict, **kwargs):
            vecs = [_unit_vec(float(i + 1)) for i in range(len(json["input"]))]
            return _mock_resp(200, json_body=_jina_200_body(vecs))

        mock_client.post.side_effect = fake_post
        service = CachedEmbeddingService(provider=provider, batch_size=100, max_concurrency=2)
        res = await service.embed_documents([f"chunk_{i}" for i in range(210)])
        assert len(res) == 210
        assert mock_client.post.await_count == 3


class TestJinaVectorAndErrorValidation:
    @pytest.mark.asyncio
    async def test_768_dimension_validation(self) -> None:
        mock_client = AsyncMock()
        mock_client.post.return_value = _mock_resp(200, json_body=_jina_200_body([[0.2] * 512]))
        provider = JinaEmbeddingProvider(api_keys=["jina_key_abc"], client=mock_client)

        with pytest.raises(DimensionMismatchError, match="expected 768"):
            await provider.embed_documents(["hello"])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad_vec",
        [
            [],
            [0.0] * 768,
            [float("nan")] + [0.1] * 767,
            [float("inf")] + [0.1] * 767,
        ],
    )
    async def test_invalid_vectors_rejected(self, bad_vec: list[float]) -> None:
        mock_client = AsyncMock()
        mock_client.post.return_value = _mock_resp(
            200, json_body={"data": [{"index": 0, "embedding": bad_vec}]}
        )
        provider = JinaEmbeddingProvider(api_keys=["jina_key_abc"], client=mock_client)

        with pytest.raises((InvalidVectorError, DimensionMismatchError)):
            await provider.embed_documents(["bad vector"])

    @pytest.mark.asyncio
    async def test_malformed_200_json_payloads_rejected(self) -> None:
        provider = JinaEmbeddingProvider(api_keys=["jina_key_json_val"])

        # 1. Invalid JSON decoding error on HTTP 200
        bad_json_resp = MagicMock(spec=httpx.Response)
        bad_json_resp.status_code = 200
        bad_json_resp.headers = {}
        bad_json_resp.text = "<html>not json</html>"
        bad_json_resp.json.side_effect = ValueError("Expecting value: line 1 column 1")

        client_bad_json = AsyncMock()
        client_bad_json.post.return_value = bad_json_resp
        provider._external_client = client_bad_json
        with pytest.raises(InvalidVectorError, match="invalid JSON response"):
            await provider.embed_documents(["a"])

        # 2. Structural payload violations (non-dict, missing/non-list data, length mismatch,
        #    invalid/duplicate/out-of-range/bool indices, bool vector elements)
        bad_bodies: list[tuple[list[str], object, type[Exception]]] = [
            (["a"], ["not", "a", "dict"], InvalidVectorError),
            (["a"], {"object": "list"}, EmbeddingError),
            (["a"], {"data": "not-a-list"}, EmbeddingError),
            (["a", "b"], {"data": [{"index": 0, "embedding": _unit_vec(1.0)}]}, EmbeddingError),
            (["a"], {"data": ["not-an-object"]}, InvalidVectorError),
            (
                ["a", "b"],
                {
                    "data": [
                        {"index": 0, "embedding": _unit_vec(1.0)},
                        {"index": 0, "embedding": _unit_vec(2.0)},
                    ]
                },
                InvalidVectorError,
            ),
            (
                ["a", "b"],
                {
                    "data": [
                        {"index": -1, "embedding": _unit_vec(1.0)},
                        {"index": 1, "embedding": _unit_vec(2.0)},
                    ]
                },
                InvalidVectorError,
            ),
            (
                ["a", "b"],
                {
                    "data": [
                        {"index": 0, "embedding": _unit_vec(1.0)},
                        {"index": 2, "embedding": _unit_vec(2.0)},
                    ]
                },
                InvalidVectorError,
            ),
            (
                ["a"],
                {"data": [{"index": True, "embedding": _unit_vec(1.0)}]},
                InvalidVectorError,
            ),
            (
                ["a"],
                {"data": [{"index": 0, "embedding": "not-a-vector"}]},
                InvalidVectorError,
            ),
            (
                ["a"],
                {"data": [{"index": 0, "embedding": [True] + [0.1] * 767}]},
                InvalidVectorError,
            ),
        ]

        for inputs, body, expected_exc in bad_bodies:
            client = AsyncMock()
            client.post.return_value = _mock_resp(200, json_body=body)  # type: ignore[arg-type]
            provider._external_client = client
            with pytest.raises(expected_exc):
                await provider.embed_documents(inputs)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", [401, 403])
    async def test_401_and_403_raise_authentication_error(self, status_code: int) -> None:
        mock_client = AsyncMock()
        mock_client.post.return_value = _mock_resp(status_code, text="Unauthorized API key")
        provider = JinaEmbeddingProvider(
            api_keys=["jina_bad_key_12345"], client=mock_client, max_retries=3
        )

        with pytest.raises(AuthenticationError) as exc_info:
            await provider.embed_documents(["code"])
        assert exc_info.value.status_code == status_code
        assert exc_info.value.retryable is False
        assert mock_client.post.await_count == 1

    @pytest.mark.asyncio
    async def test_5xx_retries_and_timeout_network_errors(self) -> None:
        mock_client = AsyncMock()
        mock_client.post.side_effect = [
            _mock_resp(502, text="bad gateway"),
            _mock_resp(503, text="unavailable"),
            _mock_resp(200, json_body=_jina_200_body([_unit_vec(1.0)])),
        ]
        provider = JinaEmbeddingProvider(
            api_keys=["jina_key_retry"], client=mock_client, max_retries=3
        )
        with patch("asyncio.sleep", new_callable=AsyncMock):
            res = await provider.embed_documents(["retry test"])
        assert len(res) == 1
        assert mock_client.post.await_count == 3

        # Timeout failure
        timeout_client = AsyncMock()
        timeout_client.post.side_effect = httpx.TimeoutException("request timed out")
        timeout_provider = JinaEmbeddingProvider(
            api_keys=["jina_key_to"], client=timeout_client, max_retries=2
        )
        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(ProviderUnavailableError) as exc_info,
        ):
            await timeout_provider.embed_query("query timeout")
        assert exc_info.value.retryable is True

        # Network error failure
        net_client = AsyncMock()
        net_client.post.side_effect = httpx.ConnectError("dns resolution failed")
        net_provider = JinaEmbeddingProvider(
            api_keys=["jina_key_net"], client=net_client, max_retries=2
        )
        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(ProviderUnavailableError) as exc_info2,
        ):
            await net_provider.embed_query("query network")
        assert exc_info2.value.retryable is True

    @pytest.mark.asyncio
    async def test_api_key_and_bearer_redaction_and_client_close(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        secret = "jina_super_secret_token_9876543210"
        mock_client = AsyncMock()
        mock_client.post.return_value = _mock_resp(
            401,
            text=f"Rejected Authorization: Bearer {secret} key={secret}",
        )
        # External client passed in should NOT be closed when aclose() runs
        provider_ext = JinaEmbeddingProvider(api_keys=[secret], client=mock_client, max_retries=1)
        with caplog.at_level(logging.ERROR, logger="ai.embeddings.jina_provider"):
            with pytest.raises(AuthenticationError) as exc_info:
                await provider_ext.embed_documents(["test"])
        assert secret not in str(exc_info.value)
        for rec in caplog.records:
            assert secret not in rec.getMessage()
            assert secret not in str(rec.__dict__)

        await provider_ext.aclose()
        mock_client.aclose.assert_not_called()

        # Owned client created lazily IS closed by aclose()
        provider_own = JinaEmbeddingProvider(api_keys=[secret])
        internal_client = provider_own._get_client()
        assert isinstance(internal_client, httpx.AsyncClient)
        await provider_own.aclose()
        assert provider_own._client is None

    @pytest.mark.asyncio
    async def test_cache_integration_hits_redis_on_second_call(self) -> None:
        store: dict[str, str] = {}

        class _FakeAsyncRedis:
            async def get(self, key: str):
                return store.get(key)

            async def setex(self, key: str, ttl: int, value: str):
                store[key] = value

            async def mget(self, keys: list[str]):
                return [store.get(k) for k in keys]

            def pipeline(self, transaction: bool = False):
                pipe = MagicMock()
                queued: list[tuple[str, str]] = []

                def _setex(k, ttl, v):
                    queued.append((k, v))

                async def _execute():
                    for k, v in queued:
                        store[k] = v

                pipe.setex.side_effect = _setex
                pipe.execute = _execute
                return pipe

        mock_client = AsyncMock()
        mock_client.post.return_value = _mock_resp(200, json_body=_jina_200_body([_unit_vec(4.0)]))
        provider = JinaEmbeddingProvider(api_keys=["jina_cache_key_123"], client=mock_client)
        svc = CachedEmbeddingService(provider=provider, redis_client=_FakeAsyncRedis())

        vec1 = await svc.embed_documents(["def cached_fn(): return 1"])
        vec2 = await svc.embed_documents(["def cached_fn(): return 1"])

        assert vec1 == vec2
        assert mock_client.post.await_count == 1
        assert svc.metrics["cache_misses"] == 1
        assert svc.metrics["cache_hits"] == 1
        assert any(":jina-embeddings-v2-base-code:" in k for k in store)


class TestEmbeddingFactory:
    def test_factory_builds_jina_and_rejects_unsupported(self) -> None:
        cfg_ok = SimpleNamespace(
            ai_embedding_provider=REQUIRED_EMBEDDING_PROVIDER,
            jina_embedding_model=REQUIRED_EMBEDDING_MODEL,
            embedding_dimensions=REQUIRED_EMBEDDING_DIMENSIONS,
            embedding_profile_version=REQUIRED_PROFILE_VERSION,
            embedding_document_task_type=REQUIRED_DOCUMENT_TASK,
            embedding_query_task_type=REQUIRED_QUERY_TASK,
            all_jina_keys=["jina_factory_key_123456"],
            embedding_max_retries=4,
            embedding_max_retry_delay_seconds=30.0,
            embedding_circuit_failure_threshold=5,
            embedding_circuit_cooldown_seconds=45.0,
            embedding_batch_size=100,
            embedding_max_concurrency=5,
            embedding_max_requests_per_minute=120,
        )
        svc = create_embedding_service(settings=cfg_ok)
        assert isinstance(svc, CachedEmbeddingService)
        assert isinstance(svc.provider, JinaEmbeddingProvider)
        assert svc.provider.model_name == "jina-embeddings-v2-base-code"
        assert svc.provider.embedding_dimensions == 768

        for bad_field, bad_val, expected_exc in [
            ("ai_embedding_provider", "gemini", ValueError),
            ("ai_embedding_provider", "local", ValueError),
            ("embedding_dimensions", 384, DimensionMismatchError),
            ("embedding_profile_version", "v2", ValueError),
            ("jina_embedding_model", "gemini-embedding-001", ValueError),
            ("embedding_document_task_type", "RETRIEVAL_DOCUMENT", ValueError),
            ("embedding_query_task_type", "CODE_RETRIEVAL_QUERY", ValueError),
            ("all_jina_keys", [], ValueError),
        ]:
            bad_cfg = SimpleNamespace(**{**vars(cfg_ok), bad_field: bad_val})
            with pytest.raises(expected_exc):
                create_embedding_provider(settings=bad_cfg)


class TestJinaRegressionFixes:
    """Regression tests for non-Jina model rejection and HALF_OPEN probe release."""

    def test_jina_rejects_prohibited_non_jina_models(self):
        from ai.embeddings.jina_provider import JinaEmbeddingProvider

        for bad_model in (
            "gemini-embedding-001",
            "models/gemini-embedding-001",
            "text-embedding-004",
            "local",
            "openai/text-embedding-3-small",
        ):
            with pytest.raises(ValueError, match="Unsupported non-Jina embedding model"):
                JinaEmbeddingProvider(api_key="jina_test_key_123456", model=bad_model)

    @pytest.mark.asyncio
    async def test_jina_half_open_probe_released_on_rate_limit_during_task_strip_retry(self):
        import asyncio
        import json

        import httpx
        from ai.embeddings.client import EmbeddingCircuitBreaker
        from ai.embeddings.jina_provider import JinaEmbeddingProvider

        cb = EmbeddingCircuitBreaker(failure_threshold=1, cooldown_seconds=0.005, provider="jina")
        cb.before_call()
        cb.record_failure()  # Moves circuit CLOSED -> OPEN; brief sleep transitions to HALF_OPEN
        await asyncio.sleep(0.01)

        acquire_calls = 0

        async def _flaky_acquire(_key: str):
            nonlocal acquire_calls
            acquire_calls += 1
            if acquire_calls == 2:
                raise RateLimitError("Distributed limit exceeded", retry_after=1.0, provider="jina")

        def transport(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content.decode())
            if "task" in payload:
                return httpx.Response(422, json={"detail": "Extra inputs are not permitted: task"})
            raise AssertionError("task-stripped request should not be sent after RateLimitError")

        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            provider = JinaEmbeddingProvider(
                api_key="jina_test_key_123456",
                client=client,
                circuit_breaker=cb,
                acquire_fn=_flaky_acquire,
                max_retries=1,
            )
            with pytest.raises(RateLimitError):
                await provider.embed_documents(["def foo(): return 1"])

        assert acquire_calls == 2
        assert cb._half_open_probe_in_flight is False
        # After cooldown elapses, circuit can probe again cleanly without deadlocking
        await asyncio.sleep(0.01)
        cb.before_call()
        cb.release_probe()
