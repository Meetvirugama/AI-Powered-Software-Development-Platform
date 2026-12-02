"""
Phase 9 Regression Test Suite — M1: Gemini Rate-Limiting, Circuit Breaker, Config & Local Embedding Isolation.

Covers:
- Per-HTTP-attempt rate-limiter acquisition across initial + retry calls (SYNC-016)
- No double RPM acquisition when EmbeddingService wraps GeminiEmbeddingProvider
- Preserved outer acquisition for generic/mock EmbeddingProviders
- Retry-After clamping and bounded exponential backoff with full jitter
- Multi-key rotation and per-key cooldowns without 20-60ms retry storms
- EmbeddingCircuitBreaker (CLOSED -> OPEN -> HALF_OPEN -> CLOSED / OPEN)
- Structured logging fields and zero raw API key leakage
- Fail-closed propagation on partial sub-batch failures
- Settings: app_commit_sha resolution, agent_github_tool_timeout_seconds, embedding_* bounds
- Local embedding ADR-008 guard, 768-dim enforcement, and EmbeddingProfile isolation
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from ai.embeddings.client import (
    AuthenticationError,
    CircuitState,
    DimensionMismatchError,
    EmbeddingCircuitBreaker,
    EmbeddingError,
    EmbeddingProfile,
    EmbeddingProvider,
    ProviderUnavailableError,
    RateLimitError,
)
from ai.embeddings.gemini_provider import GeminiEmbeddingProvider
from ai.embeddings.local_provider import (
    CodeRankEmbedProvider,
    evaluate_local_embedding_candidate,
)
from ai.embeddings.rate_limiter import (
    DistributedEmbeddingRateLimiter,
    EmbeddingRateLimitExceededError,
)
from ai.embeddings.service import CachedEmbeddingService, EmbeddingService
from app.core import config as config_module
from app.core.config import Settings
from pydantic import ValidationError


def _make_response(
    status_code: int,
    *,
    json_body: dict | None = None,
    headers: dict[str, str] | None = None,
    text: str = "",
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.text = text
    resp.json.return_value = json_body or {}
    return resp


def _vec(val: float = 0.25, dims: int = 768) -> list[float]:
    return [val] * dims


# ---------------------------------------------------------------------------
# 1. Per-Attempt Rate Limiting & No Double-Acquire (SYNC-016)
# ---------------------------------------------------------------------------


class TestPerAttemptRateLimiting:
    @pytest.mark.asyncio
    async def test_rate_limiter_acquired_on_initial_and_every_retry_attempt(self) -> None:
        """Every actual HTTP POST (1 initial + 2 retries = 3) must acquire from rate limiter."""
        limiter = MagicMock()
        limiter.acquire = AsyncMock(return_value=0.0)

        mock_client = AsyncMock()
        mock_client.post.side_effect = [
            _make_response(429, headers={"Retry-After": "0.6"}),
            _make_response(503),
            _make_response(200, json_body={"embeddings": [{"values": _vec()}]}),
        ]

        provider = GeminiEmbeddingProvider(
            api_keys=["key-alpha-123456"],
            client=mock_client,
            max_retries=4,
            rate_limiter=limiter,
        )
        assert provider.handles_rate_limiting is True

        service = EmbeddingService(provider=provider, rate_limiter=limiter)

        with patch("asyncio.sleep", new_callable=AsyncMock):
            vecs = await service.embed_documents(["def hello(): return 1"])

        assert len(vecs) == 1
        assert mock_client.post.call_count == 3
        # Exactly 3 acquisitions (one per HTTP attempt) — NO outer double-acquire!
        assert limiter.acquire.await_count == 3
        limiter.acquire.assert_awaited_with("gemini")

    @pytest.mark.asyncio
    async def test_service_wires_rate_limiter_into_gemini_provider_without_double_acquire(self) -> None:
        """Even if caller only passes rate_limiter to EmbeddingService, Gemini wires it internally."""
        limiter = MagicMock()
        limiter.acquire = AsyncMock(return_value=0.0)

        mock_client = AsyncMock()
        mock_client.post.side_effect = [
            _make_response(429),
            _make_response(200, json_body={"embeddings": [{"values": _vec()}]}),
        ]

        provider = GeminiEmbeddingProvider(
            api_keys=["key-alpha-123456"],
            client=mock_client,
            max_retries=3,
        )
        assert provider.handles_rate_limiting is False

        service = CachedEmbeddingService(provider=provider, rate_limiter=limiter)
        assert provider.handles_rate_limiting is True

        with patch("asyncio.sleep", new_callable=AsyncMock):
            vec = await service.embed_query("where is hello?")

        assert len(vec) == 768
        assert mock_client.post.call_count == 2
        assert limiter.acquire.await_count == 2

    @pytest.mark.asyncio
    async def test_generic_mock_provider_still_uses_outer_rate_limiter(self) -> None:
        """Non-Gemini / mock providers keep EmbeddingService outer acquire() behavior."""
        mock_provider = MagicMock(spec=EmbeddingProvider)
        mock_provider.provider_name = "custom_mock"
        mock_provider.embedding_dimensions = 4
        mock_provider.embed_batch = AsyncMock(return_value=[[1.0, 0.0, 0.0, 0.0]])
        mock_provider.embed = AsyncMock(return_value=[1.0, 0.0, 0.0, 0.0])

        limiter = MagicMock()
        limiter.acquire = AsyncMock(return_value=0.0)

        service = EmbeddingService(provider=mock_provider, rate_limiter=limiter)
        res = await service.embed_batch(["x"])
        assert len(res) == 1
        limiter.acquire.assert_awaited_once_with("custom_mock")

    @pytest.mark.asyncio
    async def test_rate_limiter_exceeded_surfaces_retryable_rate_limit_error(self) -> None:
        limiter = DistributedEmbeddingRateLimiter(redis=None, max_requests_per_minute=1, window_seconds=10.0)
        await limiter.acquire("gemini")

        async def _strict_acquire(prov: str) -> float:
            return await limiter.acquire(prov, max_wait_total=0.05)

        mock_client = AsyncMock()
        provider = GeminiEmbeddingProvider(
            api_keys=["key-alpha-123456"],
            client=mock_client,
            acquire_fn=_strict_acquire,
            max_retries=3,
        )
        with pytest.raises(RateLimitError) as exc_info:
            await provider.embed_documents(["code"])
        assert exc_info.value.retryable is True
        assert mock_client.post.call_count == 0

    @pytest.mark.asyncio
    async def test_rate_limiter_max_wait_does_not_oversleep(self) -> None:
        limiter = DistributedEmbeddingRateLimiter(redis=None, max_requests_per_minute=1, window_seconds=30.0)
        await limiter.acquire("gemini")
        with pytest.raises(EmbeddingRateLimitExceededError):
            await asyncio.wait_for(limiter.acquire("gemini", max_wait_total=0.08), timeout=1.0)


# ---------------------------------------------------------------------------
# 2. Retry-After, Full-Jitter Exponential Backoff & Multi-Key Cooldown
# ---------------------------------------------------------------------------


class TestBackoffAndKeyCooldown:
    @pytest.mark.asyncio
    async def test_retry_after_is_respected_and_clamped(self) -> None:
        sleep_calls: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)

        mock_client = AsyncMock()
        mock_client.post.side_effect = [
            _make_response(429, headers={"Retry-After": "0.05"}),  # clamped up to 0.5s
            _make_response(429, headers={"Retry-After": "120"}),   # clamped down to max_retry_delay=12s
            _make_response(200, json_body={"embeddings": [{"values": _vec()}]}),
        ]

        provider = GeminiEmbeddingProvider(
            api_keys=["key-one-123456"],
            client=mock_client,
            max_retries=4,
            max_retry_delay=12.0,
        )

        with patch("asyncio.sleep", new_callable=AsyncMock, side_effect=fake_sleep):
            vecs = await provider.embed_documents(["hello"])

        assert len(vecs) == 1
        assert len(sleep_calls) == 2
        assert sleep_calls[0] == pytest.approx(0.5)
        assert sleep_calls[1] == pytest.approx(12.0)

    @pytest.mark.asyncio
    async def test_retry_after_http_date_header_supported(self) -> None:
        sleep_calls: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)

        future_dt = datetime.now(UTC) + timedelta(seconds=6)
        mock_client = AsyncMock()
        mock_client.post.side_effect = [
            _make_response(429, headers={"Retry-After": format_datetime(future_dt)}),
            _make_response(200, json_body={"embeddings": [{"values": _vec()}]}),
        ]

        provider = GeminiEmbeddingProvider(
            api_keys=["key-one-123456"],
            client=mock_client,
            max_retries=3,
            max_retry_delay=30.0,
        )

        with patch("asyncio.sleep", new_callable=AsyncMock, side_effect=fake_sleep):
            await provider.embed_documents(["hello"])

        assert len(sleep_calls) == 1
        assert 3.0 <= sleep_calls[0] <= 7.0

    @pytest.mark.asyncio
    async def test_multikey_429_does_not_instant_retry_storm_and_tracks_cooldowns(self) -> None:
        """Multi-key rotation must apply >=0.5s jittered backoff and skip cooled-down keys."""
        used_keys: list[str] = []
        sleep_calls: list[float] = []

        async def fake_post(url: str, *, json: dict, headers: dict, **kwargs):
            used_keys.append(headers["x-goog-api-key"])
            if len(used_keys) == 1:
                return _make_response(429)
            if len(used_keys) == 2:
                return _make_response(429)
            return _make_response(200, json_body={"embeddings": [{"values": _vec()}]})

        async def fake_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)

        mock_client = AsyncMock()
        mock_client.post.side_effect = fake_post

        provider = GeminiEmbeddingProvider(
            api_keys=["key-aaa-111111", "key-bbb-222222", "key-ccc-333333"],
            client=mock_client,
            max_retries=4,
            key_cooldown_seconds=30.0,
        )

        with patch("asyncio.sleep", new_callable=AsyncMock, side_effect=fake_sleep):
            res = await provider.embed_documents(["chunk 1"])

        assert len(res) == 1
        assert used_keys == ["key-aaa-111111", "key-bbb-222222", "key-ccc-333333"]
        # Must NOT have 20-60ms instant retry storms!
        assert all(s >= 0.5 for s in sleep_calls), f"Unexpected short sleep: {sleep_calls}"

        # Next request should skip cooled-down keys aaa & bbb and pick ccc immediately
        used_keys.clear()
        mock_client.post.side_effect = None
        mock_client.post.return_value = _make_response(
            200, json_body={"embeddings": [{"values": _vec()}]}
        )
        await provider.embed_documents(["chunk 2"])
        assert mock_client.post.call_args.kwargs["headers"]["x-goog-api-key"] == "key-ccc-333333"

    @pytest.mark.asyncio
    async def test_403_rotates_if_other_key_available_else_raises_auth_error(self) -> None:
        mock_client = AsyncMock()
        mock_client.post.side_effect = [
            _make_response(403, text="key revoked"),
            _make_response(200, json_body={"embeddings": [{"values": _vec()}]}),
        ]
        provider = GeminiEmbeddingProvider(
            api_keys=["bad-key-111111", "good-key-222222"],
            client=mock_client,
            max_retries=3,
        )
        with patch("asyncio.sleep", new_callable=AsyncMock):
            vecs = await provider.embed_documents(["hello"])
        assert len(vecs) == 1

        # All keys failing 403 -> raises AuthenticationError
        mock_client_fail = AsyncMock()
        mock_client_fail.post.return_value = _make_response(403, text="all revoked")
        provider_fail = GeminiEmbeddingProvider(
            api_keys=["bad-key-111111", "bad-key-222222"],
            client=mock_client_fail,
            max_retries=3,
        )
        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(AuthenticationError),
        ):
            await provider_fail.embed_documents(["hello"])


# ---------------------------------------------------------------------------
# 3. Circuit Breaker (CLOSED -> OPEN -> HALF_OPEN -> CLOSED)
# ---------------------------------------------------------------------------


class TestEmbeddingCircuitBreaker:
    @pytest.mark.asyncio
    async def test_circuit_breaker_opens_fails_fast_and_recovers_via_half_open(self) -> None:
        now = [100.0]
        breaker = EmbeddingCircuitBreaker(
            failure_threshold=2,
            cooldown_seconds=45.0,
            clock=lambda: now[0],
        )
        mock_client = AsyncMock()
        mock_client.post.return_value = _make_response(429)

        provider = GeminiEmbeddingProvider(
            api_keys=["secret-gemini-key-9999"],
            client=mock_client,
            max_retries=2,
            circuit_breaker=breaker,
        )

        assert breaker.state == CircuitState.CLOSED

        with patch("asyncio.sleep", new_callable=AsyncMock):
            with pytest.raises(RateLimitError):
                await provider.embed_documents(["batch 1"])
            assert breaker.state == CircuitState.CLOSED

            with pytest.raises(RateLimitError):
                await provider.embed_documents(["batch 2"])
            assert breaker.state == CircuitState.OPEN

        # While OPEN, subsequent call must fail fast WITHOUT calling HTTP post
        calls_before = mock_client.post.call_count
        with pytest.raises(ProviderUnavailableError, match="circuit breaker is open") as exc_info:
            await provider.embed_documents(["batch 3"])
        assert exc_info.value.retryable is True
        assert mock_client.post.call_count == calls_before

        # Advance clock past cooldown -> HALF_OPEN; probe failure re-opens circuit
        now[0] += 46.0
        assert breaker.state == CircuitState.HALF_OPEN
        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(RateLimitError),
        ):
            await provider.embed_documents(["probe fail"])
        assert breaker.state == CircuitState.OPEN

        # Advance clock past cooldown again -> HALF_OPEN probe succeeds -> CLOSED
        now[0] += 46.0
        assert breaker.state == CircuitState.HALF_OPEN
        mock_client.post.return_value = _make_response(
            200, json_body={"embeddings": [{"values": _vec()}]}
        )
        vecs = await provider.embed_documents(["probe ok"])
        assert len(vecs) == 1
        assert breaker.state == CircuitState.CLOSED

    def test_half_open_allows_only_one_concurrent_probe(self) -> None:
        now = [0.0]
        breaker = EmbeddingCircuitBreaker(failure_threshold=1, cooldown_seconds=10.0, clock=lambda: now[0])
        breaker.record_failure()
        assert breaker.state == CircuitState.OPEN

        now[0] = 11.0
        assert breaker.before_call() is True
        with pytest.raises(ProviderUnavailableError, match="half-open"):
            breaker.before_call()
        breaker.release_probe()
        assert breaker.before_call() is True


# ---------------------------------------------------------------------------
# 4. Structured Logging, Redaction & Fail-Closed Partial Sub-Batches
# ---------------------------------------------------------------------------


class TestObservabilityAndFailClosed:
    @pytest.mark.asyncio
    async def test_structured_logs_emit_required_fields_and_never_leak_raw_key(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        raw_secret = "fake-gemini-key-never-leak-123456"
        mock_client = AsyncMock()
        mock_client.post.side_effect = [
            _make_response(429, text=f"quota exceeded for {raw_secret}"),
            _make_response(503, text=f"backend error {raw_secret}"),
        ]

        provider = GeminiEmbeddingProvider(
            api_keys=[raw_secret],
            client=mock_client,
            max_retries=2,
        )

        with (
            caplog.at_level(logging.WARNING, logger="ai.embeddings.gemini_provider"),
            patch("asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(ProviderUnavailableError),
        ):
            await provider.embed_documents(["a", "b", "c"])

        retry_records = [r for r in caplog.records if r.message == "gemini_embedding_retry"]
        fail_records = [r for r in caplog.records if r.message == "gemini_embedding_failed"]
        assert len(retry_records) == 1
        assert len(fail_records) == 1

        for rec in (retry_records[0], fail_records[0]):
            for field in (
                "provider",
                "model",
                "attempt",
                "max_attempts",
                "batch_size",
                "retry_delay_s",
                "status_code",
                "key_masked",
                "circuit_state",
                "final_failure_reason",
            ):
                assert hasattr(rec, field), f"Missing structured log field: {field}"
            assert raw_secret not in str(rec.__dict__)
            assert raw_secret not in rec.getMessage()

        assert retry_records[0].batch_size == 3
        assert fail_records[0].final_failure_reason is not None

    @pytest.mark.asyncio
    async def test_partial_sub_batch_failure_raises_and_never_succeeds_silently(self) -> None:
        call_num = 0

        async def fake_post(url: str, *, json: dict, headers: dict, **kwargs):
            nonlocal call_num
            call_num += 1
            count = len(json["requests"])
            if call_num == 2:
                return _make_response(500, text="internal server error")
            return _make_response(
                200,
                json_body={"embeddings": [{"values": _vec()} for _ in range(count)]},
            )

        mock_client = AsyncMock()
        mock_client.post.side_effect = fake_post
        provider = GeminiEmbeddingProvider(
            api_keys=["key-partial-123456"],
            client=mock_client,
            max_retries=1,
        )
        service = EmbeddingService(provider=provider, batch_size=2, max_concurrency=1)

        with pytest.raises(EmbeddingError):
            await service.embed_documents(["t1", "t2", "t3", "t4", "t5"])
        assert service.metrics["failures"] >= 1


# ---------------------------------------------------------------------------
# 5. Config & Local Embedding Isolation
# ---------------------------------------------------------------------------


class TestConfigAndLocalEmbeddingIsolation:
    def test_settings_defaults_and_commit_sha_resolution(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("APP_COMMIT_SHA", raising=False)
        monkeypatch.delenv("GITHUB_SHA", raising=False)
        monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
        monkeypatch.chdir(tmp_path)

        # Fallback to "unknown" when nothing set
        s_unknown = Settings(_env_file=None)
        assert s_unknown.app_commit_sha == "unknown"
        assert s_unknown.agent_github_tool_timeout_seconds == 12.0
        assert s_unknown.embedding_batch_size == 100
        assert s_unknown.embedding_max_retries == 4
        assert s_unknown.embedding_max_retry_delay_seconds == 30.0
        assert s_unknown.embedding_circuit_failure_threshold == 5
        assert s_unknown.embedding_circuit_cooldown_seconds == 45.0
        assert s_unknown.allow_local_embeddings is False

        # Marker file fallback
        (tmp_path / ".commit_sha").write_text("file-sha-abc123\n", encoding="utf-8")
        s_file = Settings(_env_file=None)
        assert s_file.app_commit_sha == "file-sha-abc123"

        # GITHUB_SHA overrides marker file
        monkeypatch.setenv("GITHUB_SHA", "gh-sha-456")
        s_gh = Settings(_env_file=None)
        assert s_gh.app_commit_sha == "gh-sha-456"

        # APP_COMMIT_SHA overrides GITHUB_SHA
        monkeypatch.setenv("APP_COMMIT_SHA", "app-sha-789")
        s_app = Settings(_env_file=None)
        assert s_app.app_commit_sha == "app-sha-789"

    def test_settings_validation_bounds(self) -> None:
        with pytest.raises(ValidationError, match="EMBEDDING_MAX_RETRIES"):
            Settings(_env_file=None, embedding_max_retries=10)
        with pytest.raises(ValidationError, match="AGENT_GITHUB_TOOL_TIMEOUT_SECONDS"):
            Settings(_env_file=None, agent_github_tool_timeout_seconds=0)

    @pytest.mark.asyncio
    async def test_local_embedding_disabled_by_default_and_rejects_384d_and_profile_mixing(self) -> None:
        report = evaluate_local_embedding_candidate()
        assert report["adr_008_default_allowed"] is False
        assert report["requires_explicit_opt_in"] is True
        assert report["dimensions"] == 768
        assert "BAAI/bge-small-en-v1.5" in report["rejected_alternatives"]

        with pytest.raises(EmbeddingError, match="ADR-008"):
            CodeRankEmbedProvider()

        # 384-dim BGE-small output rejected strictly
        local_provider = CodeRankEmbedProvider(
            allow_local_embeddings=True,
            embed_fn=lambda texts: [[0.5] * 384 for _ in texts],
        )
        with pytest.raises(DimensionMismatchError):
            await local_provider.embed_documents(["def x(): pass"])

        # Profile isolation between local_coderank and gemini
        local_service = EmbeddingService(provider=local_provider)
        with pytest.raises(EmbeddingError, match="Embedding profile mismatch"):
            local_service.validate_query_profile(EmbeddingProfile.v2_gemini(dimensions=768))
