"""End-to-end & unit regression suite for Groq-only LLM + Jina-only embeddings architecture."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from pydantic import BaseModel, Field, ValidationError

from ai.agent.orchestrator import AgentOrchestrator
from ai.embeddings.client import l2_normalize_vector
from ai.embeddings.factory import create_embedding_service
from ai.llm.client import LLMGateway
from ai.llm.groq_provider import GroqProvider
from ai.llm.schemas import (
    LLMAuthenticationError,
    LLMRateLimitError,
    LLMRequest,
    LLMTimeoutError,
    LLMToolDefinition,
    LLMToolRequest,
    LLMUnavailableError,
    LLMValidationError,
    Message,
)
from ai.pipeline import RAGPipeline
from ai.retrieval.hybrid import HybridRetriever
from ai.retrieval.reranker import CrossEncoderReranker
from ai.retrieval.vector import VectorRetriever
from ai.services.bug_detection_engine import BugDetectionEngine
from ai.services.code_review_engine import AICodeReviewEngine
from ai.services.edit_synthesizer import EditSynthesizer
from ai.services.explanation_service import CodeExplanationService
from ai.services.llm_repair_synthesizer import LLMRepairSynthesizer
from ai.services.task_planner import TaskPlanner
from ai.services.test_generation_service import TestGenerationService
from app.core.config import Settings, validate_runtime_credentials
from app.core.errors import APIError
from app.schemas.analysis import (
    AnalysisTarget,
    BugDetectionRequest,
    CodeReviewRequest,
    ExplainCodeRequest,
    ReviewTarget,
    TestGenerationRequest,
)


def _unit_vec(val: float = 0.25) -> list[float]:
    return l2_normalize_vector([val] * 768)


class _StrictDemoSchema(BaseModel):
    answer: str
    score: int = Field(default=5)


class TestGroqProviderAndGatewayOnly:
    def test_groq_initialization_and_explicit_model_preservation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("GROQ_API_KEY", raising=False)
        monkeypatch.delenv("GROQ_API_KEYS", raising=False)
        with pytest.raises(ValueError, match="No Groq API keys configured"):
            GroqProvider(api_keys=[])

        provider = GroqProvider(api_keys=["gsk_test_123"])
        assert provider.provider_name == "groq"
        assert provider.default_model == "openai/gpt-oss-120b"
        assert provider._resolve_model("openai/gpt-oss-20b") == "openai/gpt-oss-20b"
        assert provider._resolve_model("llama-3.3-70b-versatile") == "llama-3.3-70b-versatile"

        for bad_model in (
            "gemini-2.5-flash",
            "models/gemini-flash-lite-latest",
            "gpt-4o",
            "claude-3-5-sonnet",
        ):
            with pytest.raises(LLMValidationError, match="Unsupported non-Groq model"):
                provider._resolve_model(bad_model)

    @pytest.mark.asyncio
    async def test_groq_chat_completion_and_structured_json_schema(self) -> None:
        captured_payloads: list[dict] = []

        async def fake_post(url: str, *, json: dict, headers: dict, **kwargs):
            captured_payloads.append(dict(json))
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": '{"answer": "ok", "score": 10}',
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 18, "completion_tokens": 9},
                },
                request=httpx.Request("POST", url),
            )

        mock_client = AsyncMock()
        mock_client.post.side_effect = fake_post
        provider = GroqProvider(api_keys=["gsk_secret_abc"], client=mock_client)

        req = LLMRequest.create(
            model="openai/gpt-oss-120b",
            messages=[Message.user("Return structured demo")],
            response_schema=_StrictDemoSchema,
        )
        resp = await provider.generate(req)
        assert json.loads(resp.content)["score"] == 10
        assert resp.provider == "groq"
        assert captured_payloads[0]["model"] == "openai/gpt-oss-120b"
        assert captured_payloads[0]["response_format"]["type"] == "json_schema"
        assert captured_payloads[0]["response_format"]["json_schema"]["strict"] is True

    def test_streaming_payload_omits_response_format(self) -> None:
        provider = GroqProvider(api_keys=["gsk_stream_key"])
        req = LLMRequest.create(
            model="openai/gpt-oss-120b",
            messages=[Message.user("Stream JSON")],
            response_schema=_StrictDemoSchema,
            response_format={"type": "json_object"},
            stream=True,
        )
        payload = provider._build_payload(req, "openai/gpt-oss-120b", is_stream=True)
        assert "response_format" not in payload

    @pytest.mark.asyncio
    async def test_groq_streaming_tool_calling_retries_and_errors(self) -> None:
        # 1. Streaming SSE
        sse_lines = [
            'data: {"choices": [{"delta": {"content": "Hello "}}]}',
            'data: {"choices": [{"delta": {"content": "Groq"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 4, "completion_tokens": 2}}',
            "data: [DONE]",
        ]

        class _FakeStreamResp:
            status_code = 200
            headers: dict[str, str] = {}

            async def aiter_lines(self):
                for line in sse_lines:
                    yield line

            async def aread(self) -> bytes:
                return b""

        class _StreamCtx:
            async def __aenter__(self):
                return _FakeStreamResp()

            async def __aexit__(self, *args):
                return False

        stream_client = MagicMock()
        stream_client.stream.return_value = _StreamCtx()
        stream_provider = GroqProvider(api_keys=["gsk_stream"], client=stream_client)
        chunks = [
            c
            async for c in stream_provider.generate_stream(
                LLMRequest.create(
                    model="openai/gpt-oss-120b",
                    messages=[Message.user("hi")],
                    response_schema=_StrictDemoSchema,
                    stream=True,
                )
            )
        ]
        assert "".join(c.delta for c in chunks) == "Hello Groq"
        # Ensure response_format omitted in actual stream call payload
        sent_json = stream_client.stream.call_args.kwargs["json"]
        assert "response_format" not in sent_json

        # 2. Tool calling
        tc_client = AsyncMock()
        tc_client.post.return_value = httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "search_code",
                                        "arguments": '{"query": "auth"}',
                                    },
                                }
                            ],
                        },
                        "finish_reason": "tool_calls",
                    }
                ],
                "usage": {"prompt_tokens": 30, "completion_tokens": 12},
            },
            request=httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions"),
        )
        tc_provider = GroqProvider(api_keys=["gsk_tool"], client=tc_client)
        tool_resp = await tc_provider.generate_with_tools(
            LLMToolRequest.create(
                model="openai/gpt-oss-120b",
                messages=[Message.user("Find auth")],
                tools=[
                    LLMToolDefinition(
                        name="search_code",
                        description="Search code",
                        parameters={"type": "object", "properties": {"query": {"type": "string"}}},
                    )
                ],
            )
        )
        assert tool_resp.is_final is False
        assert tool_resp.tool_calls[0].name == "search_code"
        assert tool_resp.tool_calls[0].arguments == {"query": "auth"}

        # 3. Auth 401 fail-closed & 429 Retry-After exhaustion + redaction
        secret_key = "gsk_very_secret_groq_key_1234567890"
        auth_client = AsyncMock()
        auth_client.post.return_value = httpx.Response(
            401,
            text=f"Invalid Bearer {secret_key}",
            request=httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions"),
        )
        auth_provider = GroqProvider(api_keys=[secret_key], client=auth_client)
        with pytest.raises(LLMAuthenticationError) as exc_info:
            await auth_provider.generate(
                LLMRequest.create(model="openai/gpt-oss-120b", messages=[Message.user("x")])
            )
        assert secret_key not in str(exc_info.value)

        rl_client = AsyncMock()
        rl_client.post.return_value = httpx.Response(
            429,
            headers={"Retry-After": "0.1"},
            text="rate limited",
            request=httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions"),
        )
        rl_provider = GroqProvider(api_keys=["gsk_rl"], client=rl_client)
        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(LLMRateLimitError),
        ):
            await rl_provider.generate(
                LLMRequest.create(model="openai/gpt-oss-120b", messages=[Message.user("x")])
            )
        assert rl_client.post.await_count >= 2

        # 4. 5xx retries -> LLMUnavailableError
        srv_client = AsyncMock()
        srv_client.post.return_value = httpx.Response(
            503,
            text="upstream error",
            request=httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions"),
        )
        srv_provider = GroqProvider(api_keys=["gsk_srv"], client=srv_client)
        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(LLMUnavailableError),
        ):
            await srv_provider.generate(
                LLMRequest.create(model="openai/gpt-oss-120b", messages=[Message.user("x")])
            )

    @pytest.mark.asyncio
    async def test_gateway_has_no_gemini_fallback_and_engines_reject_gemini(self) -> None:
        primary = GroqProvider(api_keys=["gsk_primary"])
        gw = LLMGateway(provider=primary, fallback_provider=None)
        assert gw.fallback_provider is None

        gemini_mock_gw = SimpleNamespace(
            provider=SimpleNamespace(provider_name="gemini", default_model="gemini-3.8-flash")
        )
        for engine in (
            CodeExplanationService(llm_gateway=gemini_mock_gw),
            BugDetectionEngine(llm_gateway=gemini_mock_gw),
            AICodeReviewEngine(llm_gateway=gemini_mock_gw),
            TestGenerationService(llm_gateway=gemini_mock_gw),
        ):
            with pytest.raises(APIError, match="Only Groq is allowed"):
                engine._enforce_provider_policy(gemini_mock_gw)

    @pytest.mark.asyncio
    async def test_groq_generate_stream_errors_retries_redaction_and_aclose_lifecycle(
        self,
    ) -> None:
        # 1. 401 and 403 fail closed immediately without retrying or leaking secret
        secret_stream_key = "gsk_test_stream_secret_redaction_123456"
        for status_code in (401, 403):
            auth_calls = 0

            def _auth_handler(request: httpx.Request, code: int = status_code) -> httpx.Response:
                nonlocal auth_calls
                auth_calls += 1
                return httpx.Response(
                    code,
                    text=f"Denied Bearer {secret_stream_key}",
                    request=request,
                )

            async with httpx.AsyncClient(transport=httpx.MockTransport(_auth_handler)) as client:
                prov = GroqProvider(api_keys=[secret_stream_key], client=client)
                req = LLMRequest.create(
                    model="openai/gpt-oss-120b",
                    messages=[Message.user("Stream auth check")],
                    stream=True,
                )
                with pytest.raises(LLMAuthenticationError) as exc_info:
                    async for _ in prov.generate_stream(req):
                        pass
                assert exc_info.value.status_code == status_code
                assert secret_stream_key not in str(exc_info.value)
                assert auth_calls == 1

        # 2a. 429 rotates immediately onto healthy alternate key with zero sleep
        rl_attempts = 0
        seen_auth_headers: list[str] = []

        def _rl_handler(request: httpx.Request) -> httpx.Response:
            nonlocal rl_attempts
            rl_attempts += 1
            seen_auth_headers.append(request.headers.get("Authorization", ""))
            if rl_attempts == 1:
                return httpx.Response(
                    429,
                    headers={"Retry-After": "0.25"},
                    text="Rate limited",
                    request=request,
                )
            sse_body = (
                b'data: {"choices":[{"delta":{"content":"Recovered "}}]}\n'
                b'data: {"choices":[{"delta":{"content":"stream"},"finish_reason":"stop"}]}\n'
                b"data: [DONE]\n"
            )
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=sse_body,
                request=request,
            )

        sleep_calls: list[float] = []

        async def _record_sleep(delay: float) -> None:
            sleep_calls.append(delay)

        async with httpx.AsyncClient(transport=httpx.MockTransport(_rl_handler)) as rl_client:
            rl_prov = GroqProvider(
                api_keys=["gsk_test_stream_rl_k1", "gsk_test_stream_rl_k2"],
                client=rl_client,
            )
            with patch("asyncio.sleep", side_effect=_record_sleep):
                chunks = [
                    c
                    async for c in rl_prov.generate_stream(
                        LLMRequest.create(
                            model="openai/gpt-oss-120b",
                            messages=[Message.user("stream retry")],
                            stream=True,
                        )
                    )
                ]
            assert "".join(c.delta for c in chunks) == "Recovered stream"
            assert rl_attempts == 2
            assert sleep_calls == []
            assert seen_auth_headers[0] != seen_auth_headers[1]

        # 2b. Single-key 429 honors Retry-After sleep when no healthy alternate key remains
        single_attempts = 0
        single_sleep_calls: list[float] = []

        def _single_rl_handler(request: httpx.Request) -> httpx.Response:
            nonlocal single_attempts
            single_attempts += 1
            if single_attempts == 1:
                return httpx.Response(
                    429,
                    headers={"Retry-After": "0.25"},
                    text="Rate limited",
                    request=request,
                )
            sse_body = b'data: {"choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}]}\ndata: [DONE]\n'
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                content=sse_body,
                request=request,
            )

        async def _record_single_sleep(delay: float) -> None:
            single_sleep_calls.append(delay)

        async with httpx.AsyncClient(transport=httpx.MockTransport(_single_rl_handler)) as single_client:
            single_prov = GroqProvider(api_keys=["gsk_test_stream_rl_only"], client=single_client)
            with patch("asyncio.sleep", side_effect=_record_single_sleep):
                chunks = [
                    c
                    async for c in single_prov.generate_stream(
                        LLMRequest.create(
                            model="openai/gpt-oss-120b",
                            messages=[Message.user("stream retry single key")],
                            stream=True,
                        )
                    )
                ]
            assert "".join(c.delta for c in chunks) == "OK"
            assert single_attempts == 2
            assert single_sleep_calls == [pytest.approx(0.25)]

        # 3. 5xx exhaustion raises LLMUnavailableError with key redaction
        leak_key = "gsk_test_5xx_stream_secret_leak_999"

        def _5xx_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                503,
                text=f"Upstream error using {leak_key}",
                request=request,
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(_5xx_handler)) as srv_client:
            srv_prov = GroqProvider(api_keys=[leak_key], client=srv_client)
            with (
                patch("asyncio.sleep", new_callable=AsyncMock),
                pytest.raises(LLMUnavailableError) as exc_5xx,
            ):
                async for _ in srv_prov.generate_stream(
                    LLMRequest.create(
                        model="openai/gpt-oss-120b",
                        messages=[Message.user("503")],
                        stream=True,
                    )
                ):
                    pass
            assert leak_key not in str(exc_5xx.value)

        # 4. Timeout and network errors during stream raise LLMTimeoutError / LLMUnavailableError
        timeout_client = MagicMock()
        timeout_client.stream.side_effect = httpx.ReadTimeout(f"Timed out Bearer {leak_key}")
        timeout_prov = GroqProvider(api_keys=[leak_key], client=timeout_client)
        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(LLMTimeoutError) as exc_to,
        ):
            async for _ in timeout_prov.generate_stream(
                LLMRequest.create(
                    model="openai/gpt-oss-120b",
                    messages=[Message.user("timeout")],
                    stream=True,
                )
            ):
                pass
        assert leak_key not in str(exc_to.value)

        net_client = MagicMock()
        net_client.stream.side_effect = httpx.ConnectError(f"DNS failure {leak_key}")
        net_prov = GroqProvider(api_keys=[leak_key], client=net_client)
        with (
            patch("asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(LLMUnavailableError) as exc_net,
        ):
            async for _ in net_prov.generate_stream(
                LLMRequest.create(
                    model="openai/gpt-oss-120b",
                    messages=[Message.user("net")],
                    stream=True,
                )
            ):
                pass
        assert leak_key not in str(exc_net.value)

        # 5. aclose() lifecycle: external client untouched; owned internal client closed via gateway
        ext_client = httpx.AsyncClient()
        try:
            ext_prov = GroqProvider(api_keys=["gsk_test_ext"], client=ext_client)
            await ext_prov.aclose()
            assert ext_client.is_closed is False
        finally:
            await ext_client.aclose()

        own_prov = GroqProvider(api_keys=["gsk_test_own"])
        internal_http = own_prov._get_client()
        assert internal_http.is_closed is False
        gw = LLMGateway(provider=own_prov, fallback_provider=None)
        await gw.aclose()
        assert internal_http.is_closed is True
        assert own_prov._client is None


class TestConfigurationAndCredentialFailClosed:
    def test_settings_reject_gemini_fallbacks_and_non_jina_embeddings(self) -> None:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, ai_primary_provider="gemini")
        with pytest.raises(ValidationError):
            Settings(_env_file=None, ai_fallback_provider="groq")
        with pytest.raises(ValidationError):
            Settings(_env_file=None, agent_primary_provider="gemini")
        with pytest.raises(ValidationError):
            Settings(_env_file=None, agent_fallback_enabled=True)
        with pytest.raises(ValidationError):
            Settings(_env_file=None, ai_embedding_provider="gemini")
        with pytest.raises(ValidationError):
            Settings(_env_file=None, embedding_dimensions=384)
        with pytest.raises(ValidationError):
            Settings(_env_file=None, embedding_profile_version="v2")
        with pytest.raises(ValidationError):
            Settings(_env_file=None, groq_chat_model="gemini-2.5-flash")

        valid = Settings(
            _env_file=None,
            ai_fallback_provider="",
            agent_fallback_provider="",
            groq_api_key="gsk_valid_secret_xyz123456",
            jina_api_key="jina_valid_secret_xyz123456",
        )
        assert valid.active_chat_model == "openai/gpt-oss-120b"
        assert valid.fallback_chat_model is None
        assert valid.embedding_dimensions == 768
        assert valid.embedding_profile_version == "jina-code-v1"
        validate_runtime_credentials(valid)

    def test_missing_credentials_fail_without_leaking_secrets(self) -> None:
        groq_secret = "gsk_present_secret_never_print_999"
        missing_jina = Settings(
            _env_file=None,
            groq_api_key=groq_secret,
            jina_api_key=None,
            jina_api_keys=None,
        )
        with pytest.raises(RuntimeError) as exc_info:
            validate_runtime_credentials(missing_jina)
        msg = str(exc_info.value)
        assert "JINA_API_KEY" in msg
        assert groq_secret not in msg

        jina_secret = "jina_present_secret_never_print_999"
        missing_groq = Settings(
            _env_file=None,
            groq_api_key=None,
            groq_api_keys=None,
            jina_api_key=jina_secret,
        )
        with pytest.raises(RuntimeError) as exc_info2:
            validate_runtime_credentials(missing_groq)
        msg2 = str(exc_info2.value)
        assert "GROQ_API_KEY" in msg2
        assert jina_secret not in msg2


class TestGroqNonTruncationAndIntegratedWorkflows:
    @pytest.mark.asyncio
    async def test_services_do_not_truncate_below_6000_tokens_when_no_tpm_budget(self) -> None:
        captured_payloads: list[dict] = []

        def _groq_transport_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured_payloads.append(body)
            system_text = str(body["messages"][0].get("content", ""))
            user_text = str(body["messages"][-1].get("content", ""))

            if "EXPLANATION TARGET" in user_text:
                payload = {
                    "target": "src/big.py",
                    "summary": "Large module summary",
                    "detailed_explanation": "Walkthrough",
                    "purpose": "Process large payload",
                    "logic_flow": ["Step 1"],
                    "key_symbols": [],
                    "inputs_and_outputs": {"inputs": [], "outputs": []},
                    "edge_cases": [],
                    "failure_modes": [],
                    "citations": [],
                    "missing_context": [],
                }
            elif "BUG DETECTION TARGET" in user_text:
                payload = {"findings": [], "missing_context": []}
            elif "TEST GENERATION TARGET" in user_text:
                payload = {
                    "detected_framework": "pytest",
                    "proposed_test_path": "tests/test_big.py",
                    "test_content": "def test_ok():\n    assert True\n",
                    "covered_scenarios": [
                        {
                            "name": "normal path",
                            "category": "normal",
                            "description": "Validates basic call",
                        }
                    ],
                    "assumptions_and_warnings": [],
                }
            elif "TASK INTAKE" in user_text or "PlannerSchema" in system_text:
                payload = {
                    "summary": "Plan big module update",
                    "problem_statement": "Update large module cleanly",
                    "relevant_files": ["src/big.py"],
                    "expected_files": ["src/big.py", "tests/test_big.py"],
                    "steps": [
                        {
                            "step_id": "step_1",
                            "title": "Edit src/big.py",
                            "description": "Apply update",
                            "action_type": "edit",
                            "expected_files": ["src/big.py"],
                            "requirement_ids": ["REQ-CORE-001"],
                        },
                        {
                            "step_id": "step_2",
                            "title": "Test src/big.py",
                            "description": "Run pytest",
                            "action_type": "test",
                            "expected_files": ["tests/test_big.py"],
                            "depends_on": ["step_1"],
                            "tests_to_run": ["pytest -q"],
                            "requirement_ids": ["REQ-TEST-001"],
                        },
                    ],
                }
            elif "DIAGNOSED FAILURE" in user_text:
                payload = {
                    "edits": [
                        {
                            "file": "src/big.py",
                            "search": "x = 1\n",
                            "replace": "x = 2\n",
                        }
                    ],
                    "explanation": "Repair x assignment",
                }
            else:
                payload = {
                    "edits": [
                        {
                            "file": "src/part_0.py",
                            "search": "val = 0\n",
                            "replace": "val = 1\n",
                        }
                    ],
                    "explanation": "Update part_0",
                }
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": json.dumps(payload)},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 4200, "completion_tokens": 180},
                },
                request=request,
            )

        large_code = "\n".join(f"def fn_{i}(val):\n    return val + {i}" for i in range(600))
        assert len(large_code) > 15_000  # > 3,750 prompt tokens

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_groq_transport_handler)
        ) as http_client:
            provider = GroqProvider(
                api_keys=["gsk_test_no_tpm_budget_123"],
                client=http_client,
                tpm_budget=None,
            )
            gw = LLMGateway(provider=provider, fallback_provider=None)

            repo_id = uuid4()
            # 1. CodeExplanationService (>3,200 prompt tokens, max_tokens=2500 intact)
            explain_svc = CodeExplanationService(llm_gateway=gw)
            await explain_svc.explain(
                repo_id,
                ExplainCodeRequest(target=AnalysisTarget(type="file", path="src/big.py")),
                code_content=large_code,
            )
            assert len(captured_payloads[-1]["messages"][-1]["content"]) > 14_000
            assert captured_payloads[-1]["max_tokens"] == 2500

            # 2. BugDetectionEngine (>3,200 prompt tokens, max_tokens=2048 intact)
            bug_svc = BugDetectionEngine(llm_gateway=gw)
            await bug_svc.detect_bugs(
                repo_id,
                BugDetectionRequest(target=AnalysisTarget(type="file", path="src/big.py")),
                code_content=large_code,
            )
            assert len(captured_payloads[-1]["messages"][-1]["content"]) > 14_000
            assert captured_payloads[-1]["max_tokens"] == 2048

            # 3. TestGenerationService (>3,200 prompt tokens, max_tokens=4096 intact)
            test_svc = TestGenerationService(llm_gateway=gw)
            await test_svc.generate_tests(
                repo_id,
                TestGenerationRequest(target=AnalysisTarget(type="file", path="src/big.py")),
                code_content=large_code,
            )
            assert len(captured_payloads[-1]["messages"][-1]["content"]) > 14_000
            assert captured_payloads[-1]["max_tokens"] == 4096

            # 4. TaskPlanner (>3,200 prompt tokens, max_tokens=2048 intact)
            planner = TaskPlanner(llm_gateway=gw)
            big_task = SimpleNamespace(
                id=uuid4(),
                repository_id=repo_id,
                title="Large multi-module task",
                description="Refactor modules:\n" + large_code,
                source_type="prompt",
                base_revision="HEAD",
                target_files=["src/big.py"],
                constraints=[],
                requirements=[],
                assumptions=[],
                origin_finding_id=None,
                repair_attempts_max=3,
                created_at=datetime.now(timezone.utc),
            )
            plan = await planner.generate_plan(big_task, db=None)
            assert len(plan.steps) >= 2
            assert len(captured_payloads[-1]["messages"][-1]["content"]) > 14_000
            assert captured_payloads[-1]["max_tokens"] == 2048

            # 5. EditSynthesizer (>3,200 prompt tokens across 5 files, max_tokens=4096 intact)
            from app.schemas.plan import PlanStep

            multi_files = {
                f"src/part_{i}.py": ("val = 0\n" if i == 0 else "") + ("# padding line\n" * 240)
                for i in range(5)
            }

            class _MemWorkspace:
                def read_file(self, tid: str, path: str):
                    return SimpleNamespace(success=True, content=multi_files[path], error=None)

                def write_file(
                    self, tid: str, path: str, content: str, create_parents: bool = True
                ):
                    multi_files[path] = content
                    return SimpleNamespace(success=True, error=None)

                def record_timeline_event(self, **kwargs):
                    return None

            edit_synth = EditSynthesizer(llm_gateway=gw)
            step = PlanStep(
                step_id="step_1",
                title="Update part_0",
                description="Update val",
                action_type="edit",
                expected_files=list(multi_files.keys()),
            )
            edit_res = await edit_synth.synthesize(
                task_id="task-edit-1",
                step=step,
                workspace_manager=_MemWorkspace(),
                allowed_files=list(multi_files.keys()),
            )
            assert edit_res.status == "VALIDATED"
            assert len(captured_payloads[-1]["messages"][-1]["content"]) > 14_000
            assert captured_payloads[-1]["max_tokens"] == 4096

            # 6. LLMRepairSynthesizer (>3,200 prompt tokens, max_tokens=4096 intact)
            from app.schemas.repair import DiagnosedFailure, TracebackDiagnosisResult

            repair_files = {"src/big.py": "x = 1\n" + ("# ctx\n" * 400)}

            class _RepairWorkspace:
                def read_file(self, tid: str, path: str):
                    return SimpleNamespace(success=True, content=repair_files[path], error=None)

            diagnosis = TracebackDiagnosisResult(
                framework="pytest",
                total_failed=1,
                failures=[
                    DiagnosedFailure(
                        failure_id="f1",
                        category="TEST_FAILURE",
                        test_name="test_big",
                        file_path="src/big.py",
                        line_number=1,
                        error_type="AssertionError",
                        error_message="expected 2 got 1",
                        stack_trace_snippet=large_code,
                    )
                ],
                summary="Assertion failed in src/big.py",
            )
            repair_synth = LLMRepairSynthesizer(llm_gateway=gw)
            patch_payload = await repair_synth.synthesize_repair_async(
                task_id="task-repair-1",
                attempt_number=1,
                diagnosis=diagnosis,
                workspace_manager=_RepairWorkspace(),
                allowed_files=["src/big.py"],
            )
            assert patch_payload.target_files == ["src/big.py"]
            assert len(captured_payloads[-1]["messages"][-1]["content"]) > 14_000
            assert captured_payloads[-1]["max_tokens"] == 4096

            # 7. Opt-in tpm_budget DOES calibrate max_tokens when prompt + max_tokens > budget
            budgeted_provider = GroqProvider(
                api_keys=["gsk_test_budget_enabled"],
                client=http_client,
                tpm_budget=6000,
            )
            await budgeted_provider.generate(
                LLMRequest.create(
                    model="openai/gpt-oss-120b",
                    messages=[Message.user("EXPLANATION TARGET\n" + large_code)],
                    max_tokens=4096,
                )
            )
            assert captured_payloads[-1]["max_tokens"] < 4096
            assert captured_payloads[-1]["max_tokens"] >= 1800

    @pytest.mark.asyncio
    async def test_integrated_jina_retrieval_rag_agent_planner_and_prompt_to_pr_flow(self) -> None:
        # 1. Embedding service via centralized factory (mocked Jina HTTP)
        async def jina_post(url: str, *, json: dict, headers: dict, **kwargs):
            count = len(json["input"])
            return httpx.Response(
                200,
                json={
                    "model": "jina-embeddings-v2-base-code",
                    "data": [
                        {"index": i, "embedding": _unit_vec(0.2 + i * 0.05)} for i in range(count)
                    ],
                },
                request=httpx.Request("POST", url),
            )

        jina_client = AsyncMock()
        jina_client.post.side_effect = jina_post
        cfg = SimpleNamespace(
            ai_embedding_provider="jina",
            jina_embedding_model="jina-embeddings-v2-base-code",
            embedding_dimensions=768,
            embedding_profile_version="jina-code-v1",
            embedding_document_task_type="retrieval.passage",
            embedding_query_task_type="retrieval.query",
            all_jina_keys=["jina_int_key"],
            embedding_max_retries=2,
            embedding_max_retry_delay_seconds=5.0,
            embedding_circuit_failure_threshold=5,
            embedding_circuit_cooldown_seconds=30.0,
            embedding_batch_size=100,
            embedding_max_concurrency=2,
            embedding_max_requests_per_minute=120,
        )
        emb_service = create_embedding_service(settings=cfg, client=jina_client)
        doc_vecs = await emb_service.embed_documents(
            ["def compute_tax(amount): return amount * 0.1"]
        )
        q_vec = await emb_service.embed_query("how is tax computed?")
        assert len(doc_vecs[0]) == 768
        assert len(q_vec) == 768

        # 2. Vector -> Hybrid -> Reranker -> RAGPipeline.chat + AgentOrchestrator
        from ai.retrieval.base import CodeChunk as RetrievalChunk

        chunk = RetrievalChunk(
            id=uuid4(),
            repository_id=uuid4(),
            file_id=uuid4(),
            symbol_id=None,
            content="def compute_tax(amount):\n    return amount * 0.1\n",
            token_count=10,
            start_line=1,
            end_line=2,
            content_hash="tax1",
            file_path="billing/tax.py",
            score=0.95,
            vector_similarity=0.95,
        )
        vec_ret = VectorRetriever(db=None, embedding_service=emb_service)
        vec_ret.retrieve = AsyncMock(return_value=[chunk])  # type: ignore[method-assign]
        lex_ret = SimpleNamespace(retrieve=AsyncMock(return_value=[chunk]))
        reranker = CrossEncoderReranker()
        reranker.rerank = MagicMock(return_value=[chunk])  # type: ignore[method-assign]
        hybrid = HybridRetriever(
            vector_retriever=vec_ret,
            lexical_retriever=lex_ret,
            reranker=reranker,
        )
        retrieved = await hybrid.retrieve("compute_tax", repository_id=chunk.repository_id, top_k=3)
        assert len(retrieved) == 1
        assert retrieved[0].file_path == "billing/tax.py"

        # 3. RAGPipeline chat + AgentOrchestrator + CodeReview + TaskPlanner + EditSynthesizer
        rag_answer_json = json.dumps(
            {
                "answer": "compute_tax multiplies amount by 0.1 in billing/tax.py.",
                "sources": [{"file": "billing/tax.py", "start_line": 1, "end_line": 2}],
                "confidence": "high",
            }
        )
        review_json = json.dumps(
            {
                "summary": "Tax calculation looks clean",
                "risk_level": "LOW",
                "findings": [],
                "missing_context": [],
            }
        )
        groq_gw = SimpleNamespace(
            provider=SimpleNamespace(provider_name="groq", default_model="openai/gpt-oss-120b"),
            generate=AsyncMock(
                side_effect=[
                    SimpleNamespace(
                        content=rag_answer_json,
                        model="openai/gpt-oss-120b",
                        provider="groq",
                        input_tokens=20,
                        output_tokens=15,
                    ),
                    SimpleNamespace(
                        content=review_json,
                        model="openai/gpt-oss-120b",
                        provider="groq",
                        input_tokens=25,
                        output_tokens=10,
                    ),
                ]
            ),
            generate_with_tools=AsyncMock(
                return_value=SimpleNamespace(
                    content=rag_answer_json,
                    tool_calls=[],
                    is_final=True,
                    model="openai/gpt-oss-120b",
                    provider="groq",
                    input_tokens=30,
                    output_tokens=12,
                )
            ),
        )
        from ai.context.models import RepositoryFile as ContextRepoFile

        from ai.schemas.grounding import GroundingValidator

        gv = GroundingValidator()
        gv.validate_sources = AsyncMock(side_effect=lambda ans, repo_id, **kw: ans)  # type: ignore[method-assign]
        pipeline = RAGPipeline(retriever=hybrid, llm_gateway=groq_gw, grounding_validator=gv)
        pipeline._get_repository_files = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                ContextRepoFile(
                    id=uuid4(),
                    path="billing/tax.py",
                    language="python",
                    line_count=2,
                    size_bytes=50,
                )
            ]
        )
        chat_ans = await pipeline.chat(
            "Explain compute_tax", repository_id=chunk.repository_id, history=[]
        )
        assert "compute_tax" in chat_ans.answer

        review_engine = AICodeReviewEngine(llm_gateway=groq_gw)
        review_rep = await review_engine.review(
            chunk.repository_id,
            CodeReviewRequest(target=ReviewTarget(type="file", path="billing/tax.py")),
            code_content=chunk.content,
        )
        assert review_rep.risk_level == "LOW"

        orchestrator = AgentOrchestrator(
            llm_gateway=groq_gw,
            rag_pipeline=pipeline,
        )
        assert orchestrator._primary_provider == "groq"
        assert orchestrator._fallback_enabled is False
        assert orchestrator._fallback_provider is None
        assert orchestrator._model == "openai/gpt-oss-120b"

        # TaskPlanner + Groq LLMGateway integration (returns Groq-synthesized StructuredPlan)
        planner_gw = SimpleNamespace(
            provider=SimpleNamespace(provider_name="groq", default_model="openai/gpt-oss-120b"),
            generate=AsyncMock(
                return_value=SimpleNamespace(
                    content=json.dumps(
                        {
                            "summary": "Round compute_tax output in billing/tax.py",
                            "problem_statement": "Round computed tax to 2 decimal places in billing/tax.py",
                            "relevant_files": ["billing/tax.py"],
                            "expected_files": ["billing/tax.py", "tests/test_tax.py"],
                            "steps": [
                                {
                                    "step_id": "step_1",
                                    "title": "Round tax output",
                                    "description": "Use round(..., 2) in compute_tax",
                                    "action_type": "edit",
                                    "expected_files": ["billing/tax.py"],
                                    "requirement_ids": ["REQ-CORE-001"],
                                },
                                {
                                    "step_id": "step_2",
                                    "title": "Add unit test",
                                    "description": "Verify rounding behavior in pytest",
                                    "action_type": "test",
                                    "expected_files": ["tests/test_tax.py"],
                                    "depends_on": ["step_1"],
                                    "tests_to_run": ["pytest -q"],
                                    "requirement_ids": ["REQ-TEST-002"],
                                },
                            ],
                        }
                    ),
                    model="openai/gpt-oss-120b",
                    provider="groq",
                    input_tokens=40,
                    output_tokens=60,
                )
            ),
        )
        planner = TaskPlanner(llm_gateway=planner_gw)
        assert planner._model == "openai/gpt-oss-120b"
        mock_task = SimpleNamespace(
            id=uuid4(),
            repository_id=chunk.repository_id,
            title="Fix rounding in billing/tax.py",
            description="Round computed tax to 2 decimal places in billing/tax.py",
            source_type="prompt",
            base_revision="HEAD",
            target_files=["billing/tax.py"],
            constraints=[],
            requirements=[],
            assumptions=[],
            origin_finding_id=None,
            repair_attempts_max=3,
            created_at=datetime.now(timezone.utc),
        )
        plan = await planner.generate_plan(mock_task, db=None)
        assert planner_gw.generate.await_count >= 1
        assert len(plan.steps) >= 2
        assert plan.expected_files


class TestR5EndToEndIntegration:
    @pytest.mark.asyncio
    async def test_r5_e2e_indexing_hybrid_retrieval_and_rerank(self, tmp_path) -> None:
        from ai.retrieval.base import CodeChunk as RetrievalChunk
        from ai.retrieval.fusion import RRFFusion
        from indexer.incremental import IncrementalIndexer
        from scanner.walker import FileWalker
        from sqlalchemy import create_engine, text as sa_text
        from sqlalchemy.orm import Session

        engine = create_engine("sqlite:///:memory:")
        with engine.begin() as conn:
            conn.execute(
                sa_text(
                    "CREATE TABLE repositories (id TEXT PRIMARY KEY, name TEXT, owner TEXT, default_branch TEXT, sync_status TEXT, last_synced_at TIMESTAMP, last_indexed_commit_sha TEXT, active_index_generation INTEGER)"
                )
            )
            conn.execute(
                sa_text(
                    "CREATE TABLE repository_files (id TEXT PRIMARY KEY, repository_id TEXT, path TEXT, language TEXT, size_bytes INTEGER, line_count INTEGER, content_hash TEXT, last_indexed_at TIMESTAMP)"
                )
            )
            conn.execute(
                sa_text(
                    "CREATE TABLE code_symbols (id TEXT PRIMARY KEY, file_id TEXT, repository_id TEXT, name TEXT, kind TEXT, start_line INTEGER, end_line INTEGER, signature TEXT, parent_id TEXT, importance_score REAL)"
                )
            )
            conn.execute(
                sa_text(
                    "CREATE TABLE code_chunks (id TEXT PRIMARY KEY, repository_id TEXT, file_id TEXT, symbol_id TEXT, content TEXT, code_search_text TEXT, token_count INTEGER, embedding TEXT, start_line INTEGER, end_line INTEGER, content_hash TEXT, metadata TEXT)"
                )
            )
            conn.execute(
                sa_text(
                    "CREATE TABLE symbol_edges (id TEXT PRIMARY KEY, repository_id TEXT, source_symbol_id TEXT, target_symbol_id TEXT, target_name TEXT, edge_type TEXT, provenance TEXT, resolution_status TEXT, confidence REAL, weight REAL)"
                )
            )

        repo_id = uuid4()
        mem_db = Session(engine)
        try:
            mem_db.execute(
                sa_text(
                    "INSERT INTO repositories (id, name, owner, default_branch, sync_status) VALUES (:id, 'shop', 'acme', 'main', 'PENDING')"
                ),
                {"id": repo_id.hex},
            )
            mem_db.commit()

            (tmp_path / "billing").mkdir(parents=True)
            (tmp_path / "billing" / "tax.py").write_text(
                "def compute_tax(amount: float) -> float:\n    return round(amount * 0.18, 2)\n",
                encoding="utf-8",
            )
            (tmp_path / "auth").mkdir(parents=True)
            (tmp_path / "auth" / "tokens.py").write_text(
                "def verify_jwt_signature(token: str) -> bool:\n    return bool(token)\n",
                encoding="utf-8",
            )
            scanned = FileWalker().walk(tmp_path)
            assert len(scanned) == 2

            seen_tasks: list[str] = []

            def _semantic_vec(text_val: str) -> list[float]:
                lower = text_val.lower()
                if "tax" in lower or "billing" in lower:
                    return l2_normalize_vector([0.95, 0.05] + [0.01] * 766)
                return l2_normalize_vector([0.05, 0.95] + [0.01] * 766)

            def _jina_handler(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content.decode("utf-8"))
                seen_tasks.append(str(body.get("task")))
                assert body["model"] == "jina-embeddings-v2-base-code"
                data = [
                    {"index": idx, "embedding": _semantic_vec(item)}
                    for idx, item in enumerate(body["input"])
                ]
                return httpx.Response(
                    200, json={"model": body["model"], "data": data}, request=request
                )

            async with httpx.AsyncClient(transport=httpx.MockTransport(_jina_handler)) as jina_http:
                cfg = SimpleNamespace(
                    ai_embedding_provider="jina",
                    jina_embedding_model="jina-embeddings-v2-base-code",
                    embedding_dimensions=768,
                    embedding_profile_version="jina-code-v1",
                    embedding_document_task_type="retrieval.passage",
                    embedding_query_task_type="retrieval.query",
                    all_jina_keys=["jina_test_r5_index_key"],
                    embedding_max_retries=2,
                    embedding_max_retry_delay_seconds=5.0,
                    embedding_circuit_failure_threshold=5,
                    embedding_circuit_cooldown_seconds=30.0,
                    embedding_batch_size=100,
                    embedding_max_concurrency=2,
                    embedding_max_requests_per_minute=120,
                )
                emb_svc = create_embedding_service(settings=cfg, client=jina_http)
                indexer = IncrementalIndexer(db_session=mem_db, embedding_service=emb_svc)
                stats = await indexer.sync(repo_id, scanned, root_path=str(tmp_path))
                assert stats["indexed"] == 2
                assert "retrieval.passage" in seen_tasks

                rows = mem_db.execute(
                    sa_text(
                        "SELECT id, repository_id, file_id, symbol_id, content, token_count, embedding, start_line, end_line, content_hash, metadata FROM code_chunks WHERE repository_id = :rid"
                    ),
                    {"rid": repo_id.hex},
                ).fetchall()
                assert len(rows) == 2
                for row in rows:
                    vec = json.loads(row.embedding)
                    meta = json.loads(row.metadata)
                    assert len(vec) == 768
                    assert meta["embedding_profile_version"] == "jina-code-v1"
                    assert meta["embedding_model"] == "jina-embeddings-v2-base-code"
                    assert meta["embedding_dim"] == 768
                    assert meta["task_type"] == "retrieval.passage"
                    assert meta["l2_normalized"] is True

                # Wire VectorRetriever against persisted SQLite chunks with real cosine similarity
                class _SQLiteVectorSession:
                    async def execute(self, stmt, params=None):
                        sql_txt = str(getattr(stmt, "text", stmt))
                        if sql_txt.strip().upper().startswith("SET LOCAL"):
                            return MagicMock()
                        q_vec = json.loads(params["query_vec"])
                        scored_rows = []
                        for r in rows:
                            r_meta = json.loads(r.metadata)
                            if r_meta.get("embedding_profile_version") != params.get(
                                "profile_version"
                            ):
                                continue
                            c_vec = json.loads(r.embedding)
                            cos_sim = sum(a * b for a, b in zip(q_vec, c_vec, strict=True))
                            scored_rows.append(
                                SimpleNamespace(
                                    id=r.id,
                                    repository_id=r.repository_id,
                                    file_id=r.file_id,
                                    symbol_id=r.symbol_id,
                                    content=r.content,
                                    token_count=r.token_count,
                                    start_line=r.start_line,
                                    end_line=r.end_line,
                                    content_hash=r.content_hash,
                                    distance=1.0 - cos_sim,
                                    file_path=r_meta.get("file_path", ""),
                                    importance_score=0.5,
                                )
                            )
                        scored_rows.sort(key=lambda item: item.distance)
                        res = MagicMock()
                        res.fetchall.return_value = scored_rows[: int(params.get("top_k", 10))]
                        return res

                class _SQLiteLexicalRetriever:
                    async def retrieve(self, query: str, repository_id, top_k: int = 30, **kw):
                        terms = {w.lower() for w in query.split() if len(w) > 2}
                        hits = []
                        for r in rows:
                            r_meta = json.loads(r.metadata)
                            text_l = (r.content + " " + r_meta.get("file_path", "")).lower()
                            score = sum(1.0 for t in terms if t in text_l)
                            if score > 0:
                                hits.append(
                                    RetrievalChunk(
                                        id=r.id,
                                        repository_id=r.repository_id,
                                        file_id=r.file_id,
                                        symbol_id=r.symbol_id,
                                        content=r.content,
                                        token_count=r.token_count,
                                        start_line=r.start_line,
                                        end_line=r.end_line,
                                        content_hash=r.content_hash,
                                        file_path=r_meta.get("file_path", ""),
                                        score=score,
                                    )
                                )
                        hits.sort(key=lambda c: c.score, reverse=True)
                        return hits[:top_k]

                class _DeterministicCrossEncoder:
                    def predict(self, pairs):
                        return [
                            2.5 if "compute_tax" in chunk_txt else -0.5 for _, chunk_txt in pairs
                        ]

                vec_ret = VectorRetriever(db=_SQLiteVectorSession(), embedding_service=emb_svc)
                reranker = CrossEncoderReranker(model=_DeterministicCrossEncoder())
                hybrid = HybridRetriever(
                    vector_retriever=vec_ret,
                    lexical_retriever=_SQLiteLexicalRetriever(),
                    fusion=RRFFusion(),
                    reranker=reranker,
                )

                results = await hybrid.retrieve(
                    "how does compute_tax calculate billing tax?",
                    repository_id=repo_id,
                    top_k=2,
                )
                assert seen_tasks[-1] == "retrieval.query"
                assert results
                assert results[0].file_path == "billing/tax.py"
                assert "compute_tax" in results[0].content
        finally:
            mem_db.close()
            engine.dispose()

    @pytest.mark.asyncio
    async def test_r5_e2e_rag_chat_stream_and_agent_orchestrator_via_chat_api(
        self, client, db_session, test_user, auth_headers
    ) -> None:
        from ai.context.models import RepositoryFile as ContextRepoFile
        from ai.retrieval.base import CodeChunk as RetrievalChunk
        from ai.schemas.grounding import GroundingValidator
        from app.models.code_chunk import CodeChunk
        from app.models.github_installation import GitHubInstallation
        from app.models.repository import Repository, SyncStatus
        from app.models.repository_file import RepositoryFile

        inst = GitHubInstallation(
            id=uuid4(),
            user_id=test_user.id,
            installation_id="990123",
            account_login=test_user.login,
        )
        db_session.add(inst)
        db_session.flush()

        repo = Repository(
            id=uuid4(),
            user_id=test_user.id,
            installation_id=inst.id,
            owner=test_user.login,
            name="tax-service",
            default_branch="main",
            github_repo_id="880011",
            sync_status=SyncStatus.SYNCED,
        )
        db_session.add(repo)
        db_session.flush()

        rfile = RepositoryFile(
            id=uuid4(),
            repository_id=repo.id,
            path="billing/tax.py",
            language="Python",
            size_bytes=64,
            line_count=2,
            content_hash="taxhash1",
        )
        db_session.add(rfile)
        db_session.flush()

        db_chunk = CodeChunk(
            id=uuid4(),
            repository_id=repo.id,
            file_id=rfile.id,
            content="def compute_tax(amount):\n    return round(amount * 0.1, 2)\n",
            token_count=14,
            start_line=1,
            end_line=2,
            content_hash="taxchunk1",
            embedding=_unit_vec(0.25),
            chunk_metadata={
                "file_path": "billing/tax.py",
                "embedding_profile_version": "jina-code-v1",
            },
        )
        db_session.add(db_chunk)
        db_session.commit()

        rag_chunk = RetrievalChunk(
            id=db_chunk.id,
            repository_id=repo.id,
            file_id=rfile.id,
            symbol_id=None,
            content=db_chunk.content,
            token_count=14,
            start_line=1,
            end_line=2,
            content_hash="taxchunk1",
            file_path="billing/tax.py",
            score=0.95,
        )

        grounded_answer_obj = {
            "answer": "compute_tax rounds amount * 0.1 in billing/tax.py.",
            "sources": [{"file": "billing/tax.py", "start_line": 1, "end_line": 2}],
            "confidence": "high",
        }
        grounded_json = json.dumps(grounded_answer_obj)
        tool_call_round = 0

        def _groq_chat_handler(request: httpx.Request) -> httpx.Response:
            nonlocal tool_call_round
            body = json.loads(request.content.decode("utf-8"))
            if body.get("stream"):
                sse_payload = (
                    f"data: {json.dumps({'choices': [{'delta': {'content': grounded_json[:40]}}]})}\n"
                    f"data: {json.dumps({'choices': [{'delta': {'content': grounded_json[40:]}, 'finish_reason': 'stop'}]})}\n"
                    "data: [DONE]\n"
                ).encode("utf-8")
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/event-stream"},
                    content=sse_payload,
                    request=request,
                )

            if body.get("tools"):
                tool_call_round += 1
                if tool_call_round == 1:
                    return httpx.Response(
                        200,
                        json={
                            "choices": [
                                {
                                    "message": {
                                        "role": "assistant",
                                        "content": None,
                                        "tool_calls": [
                                            {
                                                "id": "call_r5_search",
                                                "type": "function",
                                                "function": {
                                                    "name": "search_code",
                                                    "arguments": '{"query": "compute_tax", "top_k": 3}',
                                                },
                                            }
                                        ],
                                    },
                                    "finish_reason": "tool_calls",
                                }
                            ],
                            "usage": {"prompt_tokens": 35, "completion_tokens": 12},
                        },
                        request=request,
                    )
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": "Finished reading billing/tax.py.",
                                },
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 45, "completion_tokens": 10},
                    },
                    request=request,
                )

            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": grounded_json},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 25},
                },
                request=request,
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_groq_chat_handler)
        ) as groq_http:
            provider = GroqProvider(api_keys=["gsk_test_chat_stream_r5"], client=groq_http)
            gateway = LLMGateway(provider=provider, fallback_provider=None)
            mock_retriever = SimpleNamespace(retrieve=AsyncMock(return_value=[rag_chunk]))
            gv = GroundingValidator(db_session=db_session)
            pipeline = RAGPipeline(
                retriever=mock_retriever,
                llm_gateway=gateway,
                grounding_validator=gv,
                db_session=db_session,
            )
            pipeline._get_repository_files = AsyncMock(  # type: ignore[method-assign]
                return_value=[
                    ContextRepoFile(
                        id=str(rfile.id),
                        path="billing/tax.py",
                        language="Python",
                        line_count=2,
                        size_bytes=64,
                    )
                ]
            )
            orchestrator = AgentOrchestrator(llm_gateway=gateway, rag_pipeline=pipeline)

            client.app.state.llm_gateway = gateway
            client.app.state.rag_pipeline = pipeline
            client.app.state.agent_orchestrator = orchestrator

            # 1. Verify RAGPipeline.chat_stream via /chat/stream SSE endpoint
            stream_resp = client.post(
                f"/api/v1/repositories/{repo.id}/chat/stream",
                json={"question": "How does compute_tax work?", "mode": "normal", "history": []},
                headers=auth_headers,
            )
            assert stream_resp.status_code == 200
            stream_text = stream_resp.text
            assert "event: meta" in stream_text
            assert "event: status" in stream_text
            assert "event: answer" in stream_text
            assert "event: done" in stream_text
            assert "billing/tax.py" in stream_text

            # 2. Verify chat.py agentic mode -> AgentOrchestrator.run -> ToolExecutor -> grounded answer
            agentic_resp = client.post(
                f"/api/v1/repositories/{repo.id}/chat",
                json={
                    "question": "Inspect compute_tax implementation",
                    "mode": "agentic",
                    "history": [],
                },
                headers=auth_headers,
            )
            assert agentic_resp.status_code == 200
            agentic_data = agentic_resp.json()
            assert "compute_tax" in agentic_data["answer"]
            assert any(s["file"] == "billing/tax.py" for s in agentic_data["sources"])
            assert tool_call_round == 2
            assert agentic_data["agent_metadata"]["tool_calls"] >= 1
            assert agentic_data["agent_metadata"]["provider"] == "groq"

    @pytest.mark.asyncio
    async def test_r5_e2e_prompt_to_pr_workflow_with_groq_and_git_workspace(
        self, tmp_path, db_session, test_user, task_git, monkeypatch
    ) -> None:
        from app.models.github_installation import GitHubInstallation
        from app.models.repository import Repository, SyncStatus
        from app.models.repository_file import RepositoryFile
        from app.models.task import Task, TaskStatus
        from app.repositories.task_repository import TaskRepository
        from app.schemas.workspace import (
            WorkspaceCommitRequest,
            WorkspaceCreateRequest,
            WorkspacePushRequest,
            WorkspaceStartExecutionRequest,
        )
        from app.services.git_branch import GitBranchService, format_agent_branch_name
        from sandbox.diff_verifier import WorkspaceDiffVerifier
        from sandbox.workspace_manager import WorkspaceManager

        # 1. Provision real bare remote + local repo + DB records
        remote_repo = tmp_path / "remote.git"
        task_git(tmp_path, "init", "--bare", str(remote_repo))

        source_repo = tmp_path / "source_repo"
        source_repo.mkdir()
        task_git(source_repo, "init", "-b", "main")
        (source_repo / "billing").mkdir()
        (source_repo / "billing" / "tax.py").write_text(
            "def compute_tax(amount: float) -> float:\n    return amount * 0.1\n",
            encoding="utf-8",
        )
        (source_repo / "tests").mkdir()
        (source_repo / "tests" / "test_tax.py").write_text(
            "from billing.tax import compute_tax\n\n"
            "def test_compute_tax():\n"
            "    assert compute_tax(10.0) == 1.0\n",
            encoding="utf-8",
        )
        task_git(source_repo, "add", ".")
        task_git(source_repo, "commit", "-m", "Initial commit")
        task_git(source_repo, "remote", "add", "origin", str(remote_repo))
        task_git(source_repo, "push", "-u", "origin", "main")
        base_sha = task_git(source_repo, "rev-parse", "HEAD")

        inst = GitHubInstallation(
            id=uuid4(),
            user_id=test_user.id,
            installation_id="991234",
            account_login=test_user.login,
        )
        db_session.add(inst)
        db_session.flush()

        repo = Repository(
            id=uuid4(),
            user_id=test_user.id,
            installation_id=inst.id,
            owner=test_user.login,
            name="billing-app",
            default_branch="main",
            github_repo_id="881234",
            sync_status=SyncStatus.SYNCED,
        )
        db_session.add(repo)
        db_session.flush()

        db_session.add(
            RepositoryFile(
                id=uuid4(),
                repository_id=repo.id,
                path="billing/tax.py",
                language="Python",
                size_bytes=56,
                line_count=2,
                content_hash="taxbasehash",
            )
        )
        db_session.flush()

        task_repo = TaskRepository(db_session)
        task = Task(
            id=uuid4(),
            repository_id=repo.id,
            user_id=test_user.id,
            title="Round compute_tax output",
            description="Round compute_tax to 2 decimal places in billing/tax.py",
            source_type="USER_PROMPT",
            base_revision=base_sha,
            requirements=[
                {
                    "id": "REQ-CORE-001",
                    "description": "Round compute_tax to 2 decimal places",
                    "target_files": ["billing/tax.py"],
                }
            ],
            status=TaskStatus.CREATED.value,
        )
        db_session.add(task)
        db_session.commit()

        # 2. Real GroqProvider + LLMGateway serving TaskPlanner and EditSynthesizer
        def _groq_p2p_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            user_text = str(body["messages"][-1].get("content", ""))
            if "TASK INTAKE" in user_text:
                content = json.dumps(
                    {
                        "summary": "Round compute_tax output in billing/tax.py",
                        "problem_statement": "Round computed tax to 2 decimal places",
                        "relevant_files": ["billing/tax.py"],
                        "expected_files": ["billing/tax.py"],
                        "steps": [
                            {
                                "step_id": "step_1",
                                "title": "Update compute_tax",
                                "description": "Wrap return expression in round(..., 2)",
                                "action_type": "edit",
                                "expected_files": ["billing/tax.py"],
                                "requirement_ids": ["REQ-CORE-001"],
                            }
                        ],
                    }
                )
            else:
                content = json.dumps(
                    {
                        "explanation": "Round compute_tax output to 2 decimals.",
                        "edits": [
                            {
                                "file": "billing/tax.py",
                                "search": "def compute_tax(amount: float) -> float:\n    return amount * 0.1\n",
                                "replace": "def compute_tax(amount: float) -> float:\n    return round(amount * 0.1, 2)\n",
                            }
                        ],
                    }
                )
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": content},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 40, "completion_tokens": 30},
                },
                request=request,
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(_groq_p2p_handler)) as groq_http:
            gw = LLMGateway(
                provider=GroqProvider(api_keys=["gsk_test_p2p_key_123"], client=groq_http),
                fallback_provider=None,
            )

            # 3. Generate plan + approve plan
            planner = TaskPlanner(llm_gateway=gw)
            plan_schema = await planner.generate_plan(task, db=db_session)
            assert "billing/tax.py" in plan_schema.expected_files

            saved_plan = task_repo.save_plan(
                task=task, plan_schema=plan_schema, actor_id=test_user.id
            )
            task_repo.approve_plan(task=task, approver_id=test_user.id, comment="LGTM")
            db_session.commit()

            # 4. Provision workspace, synthesize edit, verify diff, commit, push, create Draft PR
            wm = WorkspaceManager(base_workspaces_dir=tmp_path / "workspaces")
            branch_name = format_agent_branch_name(task.id)
            ws_meta = wm.create_workspace(
                WorkspaceCreateRequest(
                    task_id=str(task.id),
                    repository_id=str(repo.id),
                    base_revision=base_sha,
                    branch_name=branch_name,
                    repository_root=str(source_repo),
                )
            )
            assert ws_meta is not None
            assert Path(ws_meta.workspace_path).is_dir()

            start_res = wm.start_execution(
                WorkspaceStartExecutionRequest(
                    task_id=str(task.id),
                    plan_version=saved_plan.plan_version,
                    approved_base_revision=base_sha,
                    task_status=TaskStatus.APPROVED.value,
                )
            )
            assert start_res.success is True

            edit_step = next(
                (
                    s
                    for s in plan_schema.steps
                    if str(getattr(s, "action_type", "")).lower() in {"edit", "modify"}
                    and "billing/tax.py" in (getattr(s, "expected_files", []) or [])
                ),
                plan_schema.steps[0],
            )
            edit_result = await EditSynthesizer(llm_gateway=gw).synthesize(
                task_id=str(task.id),
                step=edit_step,
                workspace_manager=wm,
                allowed_files=plan_schema.expected_files,
            )
            assert edit_result.status == "VALIDATED"
            assert edit_result.changed_files == ["billing/tax.py"]

            diff_res = wm.get_workspace_diff(str(task.id))
            diff_val = WorkspaceDiffVerifier().validate_diff(
                diff_res, allowed_files=plan_schema.expected_files
            )
            assert diff_val.is_valid is True
            assert diff_val.modified_files == ["billing/tax.py"]

            commit_res = wm.commit_task_changes(
                WorkspaceCommitRequest(
                    task_id=str(task.id),
                    message="Round compute_tax output",
                    branch_name=branch_name,
                    files=["billing/tax.py"],
                )
            )
            assert commit_res.success is True
            assert commit_res.commit_sha

            push_res = wm.push_task_branch(
                WorkspacePushRequest(
                    task_id=str(task.id),
                    branch_name=branch_name,
                    remote_url=str(remote_repo),
                    publication_authorized=True,
                )
            )
            assert push_res.success is True

            fake_gh_client = AsyncMock()
            fake_gh_client.get_branch = AsyncMock(return_value={"name": branch_name})
            fake_gh_client.create_pull_request = AsyncMock(
                return_value={
                    "number": 42,
                    "html_url": f"https://github.com/{test_user.login}/billing-app/pull/42",
                    "title": "[Draft] Round compute_tax output",
                    "state": "open",
                    "draft": True,
                    "head": {"ref": branch_name, "sha": commit_res.commit_sha},
                    "base": {"ref": "main"},
                }
            )
            branch_svc = GitBranchService(db=db_session, client=fake_gh_client)
            pr_body = wm.format_draft_pr_summary(
                task_id=str(task.id),
                title="Round compute_tax output",
                head_branch=branch_name,
                base_branch="main",
                diff_result=diff_res,
                latest_test=None,
            )
            pr_info = await branch_svc.publish_task_draft_pr(
                repository_id=repo.id,
                task_id=task.id,
                workspace_path=ws_meta.workspace_path,
                publication_authorized=True,
                base_branch="main",
                pr_title="[Draft] Round compute_tax output",
                pr_body=pr_body,
                user_id=test_user.id,
            )
            assert pr_info.draft is True
            assert pr_info.number == 42
            assert pr_info.head_ref == branch_name
            fake_gh_client.create_pull_request.assert_awaited_once()
            assert fake_gh_client.create_pull_request.call_args.kwargs["draft"] is True

    @pytest.mark.asyncio
    async def test_r5_direct_lifespan_and_sync_worker_production_credentials_fail_closed(
        self, monkeypatch
    ) -> None:
        from fastapi import FastAPI

        from app.core import lifespan as lifespan_mod
        from app.workers import sync_worker as worker_mod

        groq_present = "gsk_test_prod_present_999"
        jina_present = "jina_test_prod_present_999"

        prod_missing_jina = Settings(
            _env_file=None,
            app_env="production",
            jwt_secret="test-prod-secret-key-with-plenty-of-entropy-123456",
            cookie_secure=True,
            cors_allowed_origins="https://app.example.com",
            groq_api_key=groq_present,
            jina_api_key=None,
            jina_api_keys=None,
        )
        prod_missing_groq = Settings(
            _env_file=None,
            app_env="production",
            jwt_secret="test-prod-secret-key-with-plenty-of-entropy-123456",
            cookie_secure=True,
            cors_allowed_origins="https://app.example.com",
            groq_api_key=None,
            groq_api_keys=None,
            jina_api_key=jina_present,
        )

        # 1. Direct API lifespan(app) fails closed when JINA_API_KEY or GROQ_API_KEY missing
        monkeypatch.setattr(lifespan_mod, "settings", prod_missing_jina)
        with pytest.raises(RuntimeError) as api_exc1:
            async with lifespan_mod.lifespan(FastAPI()):
                pass
        assert "JINA_API_KEY" in str(api_exc1.value)
        assert groq_present not in str(api_exc1.value)

        monkeypatch.setattr(lifespan_mod, "settings", prod_missing_groq)
        with pytest.raises(RuntimeError) as api_exc2:
            async with lifespan_mod.lifespan(FastAPI()):
                pass
        assert "GROQ_API_KEY" in str(api_exc2.value)
        assert jina_present not in str(api_exc2.value)

        # 2. Standalone run_worker() and HTTP _worker_lifespan() fail closed before touching Redis
        redis_called = False

        async def _unexpected_redis():
            nonlocal redis_called
            redis_called = True
            return MagicMock()

        monkeypatch.setattr(worker_mod, "get_redis_async", _unexpected_redis)
        monkeypatch.setattr(worker_mod, "get_settings", lambda: prod_missing_jina)

        with pytest.raises(RuntimeError) as w_exc1:
            await worker_mod.run_worker()
        assert "JINA_API_KEY" in str(w_exc1.value)
        assert groq_present not in str(w_exc1.value)
        assert redis_called is False

        with pytest.raises(RuntimeError) as wl_exc:
            async with worker_mod._worker_lifespan(FastAPI()):
                pass
        assert "JINA_API_KEY" in str(wl_exc.value)
        assert groq_present not in str(wl_exc.value)
        assert redis_called is False

        monkeypatch.setattr(worker_mod, "get_settings", lambda: prod_missing_groq)
        with pytest.raises(RuntimeError) as w_exc2:
            await worker_mod.run_worker()
        assert "GROQ_API_KEY" in str(w_exc2.value)
        assert jina_present not in str(w_exc2.value)
        assert redis_called is False

    @pytest.mark.asyncio
    async def test_sync_worker_delegates_fallback_branch_to_factory_when_embedding_service_patched(
        self, db_session, test_user, monkeypatch
    ) -> None:
        from app.models.github_installation import GitHubInstallation
        from app.models.repository import Repository, SyncStatus
        from app.models.sync_job import SyncJob, SyncJobStatus
        from app.services import sync_worker

        inst = GitHubInstallation(
            id=uuid4(),
            user_id=test_user.id,
            installation_id="991999",
            account_login=test_user.login,
        )
        db_session.add(inst)
        db_session.flush()
        repo = Repository(
            id=uuid4(),
            user_id=test_user.id,
            installation_id=inst.id,
            owner=test_user.login,
            name="factory-seam-repo",
            default_branch="main",
            github_repo_id="881999",
            sync_status=SyncStatus.NOT_SYNCED,
        )
        db_session.add(repo)
        db_session.flush()
        job = SyncJob(
            id=uuid4(),
            repository_id=repo.id,
            user_id=test_user.id,
            status=SyncJobStatus.QUEUED,
        )
        db_session.add(job)
        db_session.commit()

        monkeypatch.setattr(sync_worker, "SessionLocal", lambda: db_session)
        monkeypatch.setattr(db_session, "close", lambda: None)

        cfg = Settings(
            _env_file=None,
            app_env="testing",
            jina_api_key="jina_test_factory_seam_key",
        )
        monkeypatch.setattr(sync_worker, "get_settings", lambda: cfg)

        mock_emb_svc = MagicMock()
        mock_emb_svc.provider = MagicMock(provider_name="jina")
        mock_emb_svc.aclose = AsyncMock()
        monkeypatch.setattr(sync_worker, "EmbeddingService", lambda **kw: mock_emb_svc)

        factory_calls: list[dict] = []
        orig_factory = sync_worker.create_embedding_service

        def _spy_factory(*args, **kwargs):
            factory_calls.append(kwargs)
            return orig_factory(*args, **kwargs)

        monkeypatch.setattr(sync_worker, "create_embedding_service", _spy_factory)

        mock_gh = MagicMock()
        mock_gh.clone_repository = AsyncMock()
        mock_walker = MagicMock()
        mock_walker.walk.return_value = []
        monkeypatch.setattr(sync_worker, "FileWalker", lambda: mock_walker)
        mock_indexer = MagicMock()
        mock_indexer.sync = AsyncMock(side_effect=RuntimeError("stop after factory"))
        monkeypatch.setattr(sync_worker, "IncrementalIndexer", lambda **kw: mock_indexer)

        await sync_worker.process_sync_job(
            job_id=job.id,
            repository_id=repo.id,
            user_id=test_user.id,
            github_service=mock_gh,
            redis_client=AsyncMock(),
        )
        assert len(factory_calls) == 1
        assert factory_calls[0]["use_cache"] is False
        assert factory_calls[0]["service_cls"] is sync_worker.EmbeddingService


class TestGroqRegressionFixes:
    """Regression tests covering strict schema normalization, retry propagation, streaming safety, and fallback checks."""

    def test_build_strict_groq_json_schema_all_production_schemas(self):
        from ai.llm.groq_provider import build_strict_groq_json_schema
        from ai.pipeline import RepositoryAnswer
        from ai.services.bug_detection_engine import _LLMBugFindingsEnvelope
        from ai.services.code_review_engine import _LLMReviewOutputEnvelope
        from ai.services.explanation_service import CodeExplanation
        from ai.services.task_planner import PlannerSchema
        from ai.services.test_generation_service import TestGenerationResult

        for freeform_cls in (RepositoryAnswer, TestGenerationResult, PlannerSchema):
            spec = build_strict_groq_json_schema(freeform_cls)
            assert spec["type"] == "json_schema"
            assert spec["json_schema"]["strict"] is False

        def _assert_strict_nodes(node, path="$"):
            if isinstance(node, dict):
                if node.get("type") == "object":
                    assert node.get("additionalProperties") is False, (
                        f"{path}: expected additionalProperties=False, got {node.get('additionalProperties')}"
                    )
                    props = node.get("properties")
                    if isinstance(props, dict):
                        req = set(node.get("required") or [])
                        assert set(props.keys()).issubset(req), (
                            f"{path}: missing required keys {sorted(set(props.keys()) - req)}"
                        )
                for k, v in node.items():
                    _assert_strict_nodes(v, f"{path}.{k}")
            elif isinstance(node, list):
                for idx, item in enumerate(node):
                    _assert_strict_nodes(item, f"{path}[{idx}]")

        for strict_cls in (_LLMBugFindingsEnvelope, _LLMReviewOutputEnvelope, CodeExplanation):
            spec = build_strict_groq_json_schema(strict_cls)
            assert spec["type"] == "json_schema"
            assert spec["json_schema"]["strict"] is True
            _assert_strict_nodes(spec["json_schema"]["schema"])

    @pytest.mark.asyncio
    async def test_groq_generate_inline_400_413_404_retries_do_not_mask_401_or_429(
        self, monkeypatch
    ):
        import asyncio
        from unittest.mock import AsyncMock

        import httpx
        from ai.llm.client import (
            LLMAuthenticationError,
            LLMRateLimitError,
            LLMRequest,
        )
        from ai.llm.groq_provider import GroqProvider
        from ai.llm.schemas import Message
        from ai.services.explanation_service import CodeExplanation

        monkeypatch.setattr(asyncio, "sleep", AsyncMock())

        # Case A: 400 (json_schema unsupported) inline retry receives 401 -> raises LLMAuthenticationError
        calls_400 = []

        def transport_400(request: httpx.Request) -> httpx.Response:
            calls_400.append(request)
            if len(calls_400) == 1:
                return httpx.Response(
                    400, json={"error": {"message": "json_schema strict rejected"}}
                )
            return httpx.Response(401, json={"error": {"message": "Invalid API key gsk_secret"}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(transport_400)) as client:
            provider = GroqProvider(api_keys=["gsk_test_1"], client=client)
            with pytest.raises(LLMAuthenticationError):
                await provider.generate(
                    LLMRequest(
                        model="openai/gpt-oss-120b",
                        messages=[Message(role="user", content="Explain")],
                        response_schema=CodeExplanation,
                        response_schema_mode="strict",
                    )
                )
        assert len(calls_400) == 2

        # Case B: 413 (max_tokens > 1800) inline retry receives 401 -> raises LLMAuthenticationError
        calls_413 = []

        def transport_413(request: httpx.Request) -> httpx.Response:
            calls_413.append(request)
            if len(calls_413) == 1:
                return httpx.Response(413, json={"error": {"message": "Request too large"}})
            return httpx.Response(401, json={"error": {"message": "Invalid API key"}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(transport_413)) as client:
            provider = GroqProvider(api_keys=["gsk_test_1"], client=client)
            with pytest.raises(LLMAuthenticationError):
                await provider.generate(
                    LLMRequest(
                        model="openai/gpt-oss-120b",
                        messages=[Message(role="user", content="Summarize")],
                        max_tokens=4096,
                    )
                )
        assert len(calls_413) == 2

        # Case C: 404 (alternate supported model fallback) inline retry receives 429 -> raises LLMRateLimitError
        calls_404 = []

        def transport_404(request: httpx.Request) -> httpx.Response:
            calls_404.append(request)
            if len(calls_404) == 1:
                return httpx.Response(404, json={"error": {"message": "Model not found"}})
            return httpx.Response(
                429,
                headers={"Retry-After": "0"},
                json={"error": {"message": "Rate limit exceeded"}},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(transport_404)) as client:
            provider = GroqProvider(api_keys=["gsk_test_1"], client=client)
            with pytest.raises(LLMRateLimitError):
                await provider.generate(
                    LLMRequest(
                        model="llama-3.3-70b-versatile",
                        messages=[Message(role="user", content="Hello")],
                    )
                )
        assert len(calls_404) >= 2

    @pytest.mark.asyncio
    async def test_groq_generate_stream_midstream_timeout_after_chunk_does_not_retry(
        self, monkeypatch
    ):
        import asyncio
        from unittest.mock import AsyncMock

        import httpx
        from ai.llm.client import LLMRequest, LLMTimeoutError
        from ai.llm.groq_provider import GroqProvider
        from ai.llm.schemas import Message

        monkeypatch.setattr(asyncio, "sleep", AsyncMock())
        attempts = 0

        class _MidstreamFailStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices":[{"delta":{"content":"hello "},"finish_reason":null}]}\n\n'
                raise httpx.ReadTimeout("midstream network drop")

        def transport(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            return httpx.Response(200, stream=_MidstreamFailStream())

        chunks = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            provider = GroqProvider(api_keys=["gsk_test_1"], client=client)
            with pytest.raises(LLMTimeoutError):
                async for chunk in provider.generate_stream(
                    LLMRequest(
                        model="openai/gpt-oss-120b",
                        messages=[Message(role="user", content="Stream")],
                        stream=True,
                    )
                ):
                    chunks.append(chunk.delta)

        assert attempts == 1
        assert chunks == ["hello "]

    def test_ai_quality_evaluator_rejects_unpermitted_fallback_provider(self):
        from types import SimpleNamespace

        from ai.services.ai_quality_evaluator import AIQualityEvaluator

        evaluator = AIQualityEvaluator(permitted_providers={"groq"})
        gateway = SimpleNamespace(
            provider=SimpleNamespace(provider_name="groq", _model="openai/gpt-oss-120b"),
            fallback_provider=SimpleNamespace(provider_name="gemini"),
            fallback_active=False,
        )
        check = evaluator.validate_provider(gateway)
        assert check.is_allowed is False
        assert check.status == "INVALID_PROVIDER"
        assert "gemini" in check.message.lower()
