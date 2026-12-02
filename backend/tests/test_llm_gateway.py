"""
Unit tests for LLM Gateway — Day 2 requirements.
Owner: Meet — W1-12

Tests:
    1. test_retry_on_429            — mock OpenAI returning 429 then 200; verify 3 attempts max.
    2. test_llm_response_type       — verify gateway always returns LLMResponse, never a raw dict.
    3. test_retry_exhaustion_raises — 429 on all attempts raises LLMRateLimitError.
    4. test_structured_output_validated — response_schema triggers JSON validation.
    5. test_token_counts_populated  — input_tokens / output_tokens extracted correctly.
    6. test_timeout_raises          — httpx timeout → LLMTimeoutError.

Run with:
    pytest backend/tests/test_llm_gateway.py -v
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _groq_success_payload(content: str = "Hello!", model: str = "llama-3.3-70b-versatile") -> dict[str, Any]:
    """Minimal Groq chat completion wire response structure."""
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "total_tokens": 150,
        },
    }


def _make_http_response(status_code: int, json_body: dict | None = None) -> MagicMock:
    """Create a mock httpx.Response-like object."""
    mock_resp = MagicMock()
    mock_resp.status_code = status_code
    mock_resp.text = ""
    mock_resp.json.return_value = json_body or {}
    return mock_resp


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def llm_request():
    from ai.llm.schemas import LLMRequest, Message

    return LLMRequest(
        model="gpt-4o",
        messages=[Message(role="user", content="Where is authentication?")],
        temperature=0.0,
        max_tokens=512,
    )


@pytest.fixture()
def provider_and_gateway():
    """Return a real GroqProvider with a fake API key + its LLMGateway wrapper."""
    from ai.llm.client import LLMGateway
    from ai.llm.groq_provider import GroqProvider

    provider = GroqProvider(api_keys=["gsk-test-key"])
    gateway = LLMGateway(provider=provider)
    return provider, gateway


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestRetryOn429:
    """Gateway retries on 429 with exponential backoff."""

    @pytest.mark.asyncio
    async def test_retry_on_429_then_success(self, llm_request, provider_and_gateway):
        """
        Scenario: First call returns 429, second returns 200.
        Expected: Gateway succeeds (returns LLMResponse) after 1 retry.
        """
        _, gateway = provider_and_gateway
        success_payload = _groq_success_payload("Auth is in auth_service.py")

        responses = [
            _make_http_response(429),
            _make_http_response(200, success_payload),
        ]

        with (
            patch("httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=responses),
            patch("asyncio.sleep", new_callable=AsyncMock),  # skip real sleep
        ):
            from ai.llm.schemas import LLMResponse

            result = await gateway.generate(llm_request)

            assert isinstance(result, LLMResponse), (
                "Gateway must always return a typed LLMResponse, not a raw dict."
            )
            assert result.content == "Auth is in auth_service.py"

    @pytest.mark.asyncio
    async def test_retry_triggered_exactly_on_429(self, llm_request, provider_and_gateway):
        """
        Verify that the HTTP client is called more than once when 429 is received,
        confirming retry behaviour is active.
        """
        _, gateway = provider_and_gateway
        success_payload = _groq_success_payload()

        call_count = 0

        async def side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return _make_http_response(429)
            return _make_http_response(200, success_payload)

        with (
            patch("httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=side_effect),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            await gateway.generate(llm_request)

        assert call_count == 2, f"Expected 2 HTTP calls (1 retry), got {call_count}"

    @pytest.mark.asyncio
    async def test_retry_exhaustion_raises_rate_limit_error(self, llm_request, provider_and_gateway):
        """
        Scenario: All 3 attempts return 429.
        Expected: LLMRateLimitError is raised.
        """
        from ai.llm.schemas import LLMRateLimitError

        _, gateway = provider_and_gateway
        three_429s = [_make_http_response(429)] * 3

        with (
            patch("httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=three_429s),
            patch("asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(LLMRateLimitError),
        ):
            await gateway.generate(llm_request)


class TestLLMResponseType:
    """Gateway always returns a typed LLMResponse — never a raw dict."""

    @pytest.mark.asyncio
    async def test_response_is_llm_response_instance(self, llm_request, provider_and_gateway):
        """Core contract: generate() must return LLMResponse, not dict, str, or Any."""
        from ai.llm.schemas import LLMResponse

        _, gateway = provider_and_gateway
        payload = _groq_success_payload("The answer is 42.")

        with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=_make_http_response(200, payload)):
            result = await gateway.generate(llm_request)

        assert isinstance(result, LLMResponse), (
            f"Expected LLMResponse, got {type(result).__name__}"
        )

    @pytest.mark.asyncio
    async def test_token_counts_populated(self, llm_request, provider_and_gateway):
        """Token counts must be extracted from OpenAI usage field."""
        _, gateway = provider_and_gateway
        payload = _groq_success_payload()
        payload["usage"] = {"prompt_tokens": 123, "completion_tokens": 77, "total_tokens": 200}

        with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=_make_http_response(200, payload)):
            result = await gateway.generate(llm_request)

        assert result.input_tokens == 123
        assert result.output_tokens == 77

    @pytest.mark.asyncio
    async def test_latency_ms_is_positive(self, llm_request, provider_and_gateway):
        """Latency should always be a positive number."""
        _, gateway = provider_and_gateway
        payload = _groq_success_payload()

        with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=_make_http_response(200, payload)):
            result = await gateway.generate(llm_request)

        assert result.latency_ms >= 0


class TestStructuredOutput:
    """response_schema triggers JSON mode and validation."""

    @pytest.mark.asyncio
    async def test_valid_structured_output_passes(self, provider_and_gateway):
        """Valid JSON matching schema passes validation and is returned."""
        from ai.llm.schemas import LLMRequest, LLMResponse, Message

        class MySchema(BaseModel):
            answer: str
            confidence: float

        json_content = json.dumps({"answer": "It's in auth.py", "confidence": 0.95})
        payload = _groq_success_payload(content=json_content)

        _, gateway = provider_and_gateway
        request = LLMRequest(
            model="gpt-4o",
            messages=[Message(role="user", content="Where?")],
            response_schema=MySchema,
        )

        with patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=_make_http_response(200, payload)):
            result = await gateway.generate(request)

        assert isinstance(result, LLMResponse)
        assert json_content == result.content

    @pytest.mark.asyncio
    async def test_invalid_json_raises_validation_error(self, provider_and_gateway):
        """Non-JSON content when schema is set raises LLMValidationError."""
        from ai.llm.schemas import LLMRequest, LLMValidationError, Message

        class MySchema(BaseModel):
            answer: str

        bad_payload = _groq_success_payload(content="not valid JSON !!!")
        _, gateway = provider_and_gateway
        request = LLMRequest(
            model="gpt-4o",
            messages=[Message(role="user", content="Where?")],
            response_schema=MySchema,
        )

        with (
            patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=_make_http_response(200, bad_payload)),
            pytest.raises(LLMValidationError),
        ):
            await gateway.generate(request)

    @pytest.mark.asyncio
    async def test_schema_mismatch_raises_validation_error(self, provider_and_gateway):
        """JSON that doesn't match schema (missing required field) raises LLMValidationError."""
        from ai.llm.schemas import LLMRequest, LLMValidationError, Message

        class MySchema(BaseModel):
            answer: str
            confidence: float  # required

        bad_json = json.dumps({"answer": "something"})  # missing confidence
        bad_payload = _groq_success_payload(content=bad_json)

        _, gateway = provider_and_gateway
        request = LLMRequest(
            model="gpt-4o",
            messages=[Message(role="user", content="Where?")],
            response_schema=MySchema,
        )

        with (
            patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=_make_http_response(200, bad_payload)),
            pytest.raises(LLMValidationError),
        ):
            await gateway.generate(request)


class TestTimeoutHandling:
    """httpx.TimeoutException → LLMTimeoutError."""

    @pytest.mark.asyncio
    async def test_timeout_raises_llm_timeout_error(self, llm_request, provider_and_gateway):
        import httpx
        from ai.llm.schemas import LLMTimeoutError

        _, gateway = provider_and_gateway

        with (
            patch("httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=httpx.TimeoutException("timed out")),
            patch("asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(LLMTimeoutError),
        ):
            await gateway.generate(llm_request)


# ===========================================================================
# SDE-3 Enhancements
# ===========================================================================


class TestSDE3GatewayFeatures:
    """Tests for SDE-3 production additions: fallback provider, message coercion, response helpers."""

    def test_message_coercion_and_serialization(self):
        from ai.llm.schemas import Message

        msg = Message.from_dict({"role": "user", "content": "hello"})
        assert msg.role == "user"
        assert msg.to_dict() == {"role": "user", "content": "hello"}

        msg_any = Message.from_any({"role": "assistant", "content": "world"})
        assert msg_any.role == "assistant"
        assert Message.from_any(msg_any) is msg_any

    def test_llm_request_create_convenience(self):
        from ai.llm.schemas import LLMRequest

        req = LLMRequest.create(
            model="gpt-4o",
            messages=[
                {"role": "system", "content": "You are helpful."},
                {"role": "user", "content": "Hi"},
            ],
            temperature=0.5,
        )
        assert len(req.messages) == 2
        assert req.messages[0].role == "system"
        assert req.temperature == 0.5

    def test_llm_response_total_tokens_and_parse(self):
        from ai.llm.schemas import LLMResponse, LLMValidationError

        class AnswerSchema(BaseModel):
            topic: str
            confidence: float

        resp = LLMResponse(
            content='```json\n{"topic": "security", "confidence": 0.98}\n```',
            model="gpt-4o",
            input_tokens=100,
            output_tokens=50,
            latency_ms=120.5,
        )
        assert resp.total_tokens == 150
        parsed = resp.parse_json()
        assert parsed["topic"] == "security"

        structured = resp.parse_schema(AnswerSchema)
        assert structured.topic == "security"
        assert structured.confidence == 0.98

        bad_resp = LLMResponse(
            content="non-json output",
            model="gpt-4o",
            input_tokens=10,
            output_tokens=10,
            latency_ms=50.0,
        )
        with pytest.raises(LLMValidationError):
            bad_resp.parse_schema(AnswerSchema)

    @pytest.mark.asyncio
    async def test_gateway_fallback_provider_on_primary_outage(self, llm_request):
        from ai.llm.client import LLMGateway
        from ai.llm.schemas import LLMResponse, LLMUnavailableError

        primary_mock = AsyncMock()
        primary_mock.provider_name = "primary-mock"
        primary_mock.generate.side_effect = LLMUnavailableError("Primary 503 down")

        fallback_mock = AsyncMock()
        fallback_mock.provider_name = "fallback-mock"
        fallback_mock.generate.return_value = LLMResponse(
            content="Fallback answer",
            model="fallback-model",
            input_tokens=20,
            output_tokens=10,
            latency_ms=45.0,
        )

        gateway = LLMGateway(provider=primary_mock, fallback_provider=fallback_mock)
        result = await gateway.generate(llm_request)

        assert result.content == "Fallback answer"
        assert primary_mock.generate.call_count == 1
        assert fallback_mock.generate.call_count == 1

    @pytest.mark.asyncio
    async def test_gateway_validation_errors(self):
        from ai.llm.client import LLMGateway
        from ai.llm.schemas import LLMRequest

        mock_provider = AsyncMock()
        mock_provider.provider_name = "mock"

        gateway = LLMGateway(provider=mock_provider)

        with pytest.raises(TypeError, match="Expected LLMRequest"):
            await gateway.generate("not-a-request")  # type: ignore[arg-type]

        empty_req = LLMRequest(model="gpt-4o", messages=[])
        with pytest.raises(ValueError, match="at least one Message"):
            await gateway.generate(empty_req)

    @pytest.mark.asyncio
    async def test_gateway_async_context_manager(self, provider_and_gateway):
        _, gateway = provider_and_gateway
        async with gateway as gw:
            assert gw.provider_name == "groq"

    def test_groq_model_resolution(self):
        from ai.llm.groq_provider import GroqProvider

        provider = GroqProvider(api_keys=["gsk-test"])
        assert provider._resolve_model("openai/gpt-oss-120b") == "openai/gpt-oss-120b"
        assert provider._resolve_model("llama-3.3-70b-versatile") == "openai/gpt-oss-120b"
        assert provider._resolve_model("qwen/qwen3.8-27b") == "qwen/qwen3.8-27b"
        assert provider._resolve_model("unknown-model") == "openai/gpt-oss-120b"

    @pytest.mark.asyncio
    async def test_gateway_auth_error_no_fallback_by_default(self, llm_request):
        from ai.llm.client import LLMGateway
        from ai.llm.schemas import LLMAuthenticationError

        primary_mock = AsyncMock()
        primary_mock.provider_name = "primary-mock"
        primary_mock.generate.side_effect = LLMAuthenticationError("Bad API Key", status_code=401)

        fallback_mock = AsyncMock()
        fallback_mock.provider_name = "fallback-mock"

        gateway = LLMGateway(provider=primary_mock, fallback_provider=fallback_mock)

        with pytest.raises(LLMAuthenticationError):
            await gateway.generate(llm_request)

        assert primary_mock.generate.call_count == 1
        assert fallback_mock.generate.call_count == 0

    @pytest.mark.asyncio
    async def test_gateway_auth_error_fallback_when_enabled(self, llm_request):
        from ai.llm.client import LLMGateway
        from ai.llm.schemas import LLMAuthenticationError, LLMResponse

        primary_mock = AsyncMock()
        primary_mock.provider_name = "primary-mock"
        primary_mock.generate.side_effect = LLMAuthenticationError("Bad API Key", status_code=401)

        fallback_mock = AsyncMock()
        fallback_mock.provider_name = "fallback-mock"
        fallback_mock.generate.return_value = LLMResponse(
            content="Fallback after auth failure",
            model="fallback-model",
            input_tokens=10,
            output_tokens=10,
            latency_ms=20.0,
        )

        gateway = LLMGateway(
            provider=primary_mock,
            fallback_provider=fallback_mock,
            fallback_on_auth_error=True,
        )

        resp = await gateway.generate(llm_request)
        assert resp.content == "Fallback after auth failure"
        assert primary_mock.generate.call_count == 1
        assert fallback_mock.generate.call_count == 1

    @pytest.mark.asyncio
    async def test_gateway_aclose_both_providers_when_primary_fails(self):
        from ai.llm.client import LLMGateway

        primary_mock = AsyncMock()
        primary_mock.provider_name = "primary-mock"
        primary_mock.aclose.side_effect = RuntimeError("Primary aclose failed")

        fallback_mock = AsyncMock()
        fallback_mock.provider_name = "fallback-mock"

        gateway = LLMGateway(provider=primary_mock, fallback_provider=fallback_mock)
        with pytest.raises(RuntimeError, match="Primary aclose failed"):
            await gateway.aclose()

        assert primary_mock.aclose.call_count == 1
        assert fallback_mock.aclose.call_count == 1

    @pytest.mark.asyncio
    async def test_gateway_fallback_preserves_semantics(self):
        from ai.llm.client import LLMGateway
        from ai.llm.schemas import LLMRequest, LLMResponse, LLMUnavailableError, Message

        class DummySchema(BaseModel):
            val: str

        primary_mock = AsyncMock()
        primary_mock.provider_name = "gemini"
        primary_mock.generate.side_effect = LLMUnavailableError("503 Overloaded")

        fallback_mock = AsyncMock()
        fallback_mock.provider_name = "groq"
        fallback_mock.generate.return_value = LLMResponse(
            content='{"val": "ok"}',
            model="openai/gpt-oss-120b",
            input_tokens=15,
            output_tokens=5,
            latency_ms=30.0,
        )

        gateway = LLMGateway(provider=primary_mock, fallback_provider=fallback_mock)

        req = LLMRequest(
            model="gemini-flash-latest",
            messages=[Message(role="user", content="ping")],
            temperature=0.2,
            max_tokens=256,
            response_schema=DummySchema,
        )

        resp = await gateway.generate(req)
        assert resp.content == '{"val": "ok"}'

        # Check request sent to fallback
        fallback_req = fallback_mock.generate.call_args[0][0]
        assert fallback_req.model == "openai/gpt-oss-120b"
        assert fallback_req.temperature == 0.2
        assert fallback_req.max_tokens == 256
        assert fallback_req.response_schema is DummySchema


class TestGatewayPromptBudgetEnforcement:
    """Section 2.5 tests for pre-dispatch caps, fallback re-estimation, and HTTP serialization contracts."""

    @pytest.mark.asyncio
    async def test_gateway_exact_boundary_succeeds_and_one_token_over_blocks(self):
        from ai.context.token_budget import estimate_request_tokens
        from ai.llm.client import LLMGateway
        from ai.llm.gemini_provider import GeminiProvider
        from ai.llm.schemas import LLMRequest, Message, PromptBudgetExceededError

        provider = MagicMock(spec=GeminiProvider)
        provider.provider_name = "gemini"
        provider.default_model = "gemini-3.8-flash"
        provider.build_token_accounting_payload = lambda r: ({"model": r.model, "messages": [m.to_dict() for m in r.messages]}, r.model)
        provider.generate = AsyncMock(
            return_value=MagicMock()
        )
        from ai.llm.schemas import LLMResponse

        provider.generate = AsyncMock(
            return_value=LLMResponse(content="ok", model="gemini-3.8-flash", input_tokens=10, output_tokens=5, provider="gemini")
        )

        msg_req = LLMRequest(
            model="gemini-3.8-flash",
            messages=[Message.user("Check exact boundary arithmetic.")],
            max_tokens=100,
        )
        est = estimate_request_tokens(msg_req, provider="gemini", model="gemini-3.8-flash").estimated_tokens

        gateway = LLMGateway(
            provider=provider,
            model_context_limits={"gemini:gemini-3.8-flash": est + 100},
        )
        # Exactly at limit passes
        exact_req = msg_req.model_copy(update={"input_token_cap": est, "context_window_tokens": est + 100})
        resp = await gateway.generate(exact_req)
        assert resp.content == "ok"
        assert provider.generate.await_count == 1

        # One token over fails with zero provider dispatches
        over_req = msg_req.model_copy(update={"input_token_cap": est - 1, "context_window_tokens": est + 100})
        with pytest.raises(PromptBudgetExceededError) as exc_info:
            await gateway.generate(over_req)
        assert exc_info.value.retryable is False
        assert provider.generate.await_count == 1

    @pytest.mark.asyncio
    async def test_gateway_fallback_rechecks_and_blocks_oversized_or_unconfigured_fallback(self):
        from ai.context.token_budget import estimate_request_tokens
        from ai.llm.client import LLMGateway
        from ai.llm.gemini_provider import GeminiProvider
        from ai.llm.groq_provider import GroqProvider
        from ai.llm.schemas import (
            LLMRequest,
            LLMResponse,
            LLMToolRequest,
            LLMUnavailableError,
            Message,
            PromptBudgetExceededError,
        )

        primary = GeminiProvider(api_keys=["AIza-test-primary"])
        fallback = GroqProvider(api_keys=["gsk-test-fallback"])
        primary.generate = AsyncMock(side_effect=LLMUnavailableError("primary down"))
        fallback.generate = AsyncMock(
            return_value=LLMResponse(content="fb", model="openai/gpt-oss-120b", input_tokens=50, output_tokens=10, provider="groq")
        )
        fallback.generate_with_tools = AsyncMock()

        req = LLMRequest(
            model="gemini-3.8-flash",
            messages=[Message.user("Explain " + ("code " * 40))],
            max_tokens=100,
            input_token_cap=500,
            context_window_tokens=1000,
        )
        fb_est = estimate_request_tokens(
            fallback.build_token_accounting_payload(req)[0],
            provider="groq",
            model="openai/gpt-oss-120b",
        ).estimated_tokens

        # 1. Smaller fallback window rejects fallback with zero calls to fallback provider
        gw_small_fb = LLMGateway(
            provider=primary,
            fallback_provider=fallback,
            model_context_limits={
                "gemini:gemini-3.8-flash": 2000,
                "groq:openai/gpt-oss-120b": fb_est + 50,  # window - max_tokens(100) < fb_est
            },
        )
        with pytest.raises(PromptBudgetExceededError) as exc_info:
            await gw_small_fb.generate(req)
        assert exc_info.value.is_fallback is True
        fallback.generate.assert_not_awaited()

        # 2. Unconfigured fallback model is refused on budgeted request
        gw_unconfigured_fb = LLMGateway(
            provider=primary,
            fallback_provider=fallback,
            model_context_limits={"gemini:gemini-3.8-flash": 2000},
        )
        with pytest.raises(PromptBudgetExceededError) as exc_unconf:
            await gw_unconfigured_fb.generate(req)
        assert exc_unconf.value.reason == "missing_model_context_limit"
        fallback.generate.assert_not_awaited()

        # 3. Tool fallback request preserves budget fields cleanly
        tool_req = LLMToolRequest.create(
            model="gemini-3.8-flash",
            messages=[Message.user("Find caller")],
            max_tokens=50,
            input_token_cap=500,
            context_window_tokens=1000,
        )
        copied = gw_small_fb._build_fallback_tool_request(tool_req)
        assert copied.input_token_cap == 500
        assert copied.context_window_tokens == 1000

    @pytest.mark.asyncio
    async def test_provider_accounting_payload_matches_http_wire_payload_without_secrets(self):
        import httpx
        from ai.context.token_budget import estimate_request_tokens
        from ai.llm.gemini_provider import GeminiProvider
        from ai.llm.groq_provider import GroqProvider
        from ai.llm.schemas import LLMRequest, LLMToolDefinition, Message
        from ai.schemas.output import RepositoryAnswer

        tool = LLMToolDefinition(
            name="search_code",
            description="Search code",
            parameters={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
        )

        # Gemini HTTP mock contract check
        gemini_client = AsyncMock(spec=httpx.AsyncClient)
        gemini_client.is_closed = False
        gemini_client.post = AsyncMock(
            return_value=httpx.Response(
                200,
                json={
                    "candidates": [{"content": {"parts": [{"text": "{}"}]}, "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 42, "candidatesTokenCount": 7},
                },
                request=httpx.Request("POST", "https://generativelanguage.googleapis.com/"),
            )
        )
        g_prov = GeminiProvider(api_keys=["AIza-secret-header-token"], client=gemini_client)
        g_req = LLMRequest(
            model="gemini-3.8-flash",
            messages=[Message.system("Sys"), Message.user("Hi")],
            tools=[tool],
            max_tokens=123,
        )
        g_acct, g_model = g_prov.build_token_accounting_payload(g_req)
        resp_g = await g_prov.generate(g_req)
        sent_g = gemini_client.post.call_args.kwargs["json"]
        assert set(g_acct.keys()) - {"generationConfig"} <= set(sent_g.keys())
        assert "AIza-secret-header-token" not in json.dumps(g_acct)
        assert "maxOutputTokens" not in json.dumps(g_acct)
        assert resp_g.input_tokens == 42  # provider-reported usage stays distinct from estimator

        # Groq HTTP mock contract check
        groq_client = AsyncMock(spec=httpx.AsyncClient)
        groq_client.is_closed = False
        groq_client.post = AsyncMock(
            return_value=httpx.Response(
                200,
                json={
                    "choices": [{"message": {"role": "assistant", "content": '{"answer":"ok","sources":[],"confidence":"high"}'}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 55, "completion_tokens": 11},
                },
                request=httpx.Request("POST", "https://api.groq.com/"),
            )
        )
        q_prov = GroqProvider(api_keys=["gsk-secret-auth-key"], client=groq_client)
        q_req = LLMRequest(
            model="openai/gpt-oss-120b",
            messages=[Message.system("Sys"), Message.user("Hi")],
            response_schema=RepositoryAnswer,
            max_tokens=321,
        )
        q_acct, q_model = q_prov.build_token_accounting_payload(q_req)
        resp_q = await q_prov.generate(q_req)
        sent_q = groq_client.post.call_args.kwargs["json"]
        assert set(q_acct.keys()) <= set(sent_q.keys())
        assert "response_format" in q_acct and "response_format" in sent_q
        assert "gsk-secret-auth-key" not in json.dumps(q_acct)
        assert "max_tokens" not in q_acct
        assert estimate_request_tokens(q_acct, provider="groq", model=q_model).schema_tokens > 0
        assert resp_q.input_tokens == 55


