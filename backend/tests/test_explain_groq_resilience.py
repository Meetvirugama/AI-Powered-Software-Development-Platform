"""Regression tests for Groq strict schema, 400/413 recovery, and Explain Code resilience."""

from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from ai.context.models import ContextStatus, IntelligenceContext, TargetSnippet
from ai.llm.groq_provider import GroqProvider, build_strict_groq_json_schema
from ai.llm.schemas import LLMRequest, LLMValidationError, Message
from ai.services.explanation_service import CodeExplanationService
from app.core.config import get_settings
from app.schemas.analysis import AnalysisTarget, CodeExplanation, ExplainCodeRequest


def _walk_keys(node: object) -> set[str]:
    keys: set[str] = set()
    if isinstance(node, dict):
        keys.update(node.keys())
        for v in node.values():
            keys.update(_walk_keys(v))
    elif isinstance(node, list):
        for item in node:
            keys.update(_walk_keys(item))
    return keys


def test_build_strict_groq_json_schema_strips_unsupported_strict_keywords() -> None:
    spec = build_strict_groq_json_schema(CodeExplanation)
    assert spec["type"] == "json_schema"
    assert spec["json_schema"]["strict"] is True
    all_keys = _walk_keys(spec["json_schema"]["schema"])
    assert not all_keys.intersection(
        {"minLength", "maxLength", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "default"}
    )


@pytest.mark.asyncio
async def test_groq_400_strict_keyword_degrades_to_json_object_and_succeeds() -> None:
    seen_formats: list[object] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_formats.append(body.get("response_format"))
        if len(seen_formats) == 1:
            return httpx.Response(
                400,
                json={"error": {"message": "'minLength' is not permitted in strict mode"}},
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "purpose": "Explain module",
                                    "inputs_and_outputs": "None",
                                    "logic_flow": [],
                                    "key_symbols": [],
                                    "dependencies": [],
                                    "assumptions_and_limitations": [],
                                    "sources": [],
                                }
                            )
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 50, "completion_tokens": 40},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GroqProvider(api_keys=["gsk_test_key_1"], client=client)
        resp = await provider.generate(
            LLMRequest(
                model="openai/gpt-oss-120b",
                messages=[Message(role="user", content="Explain auth.py")],
                response_schema=CodeExplanation,
            )
        )

    assert json.loads(resp.content)["purpose"] == "Explain module"
    assert len(seen_formats) == 2
    assert isinstance(seen_formats[0], dict) and seen_formats[0]["type"] == "json_schema"
    assert seen_formats[1] == {"type": "json_object"}


@pytest.mark.asyncio
async def test_groq_413_progressively_compacts_tokens_schema_and_prompt() -> None:
    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(body)
        if len(seen_payloads) < 5:
            return httpx.Response(
                413,
                json={"error": {"message": "Request too large for model on TPM: Limit 8000"}},
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "purpose": "Compacted explanation",
                                    "inputs_and_outputs": "Returns dict",
                                }
                            )
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 900, "completion_tokens": 30},
            },
        )

    big_prompt = "Explain this file:\n" + ("x = 1\n" * 2000)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = GroqProvider(api_keys=["gsk_test_key_1"], client=client)
        resp = await provider.generate(
            LLMRequest(
                model="openai/gpt-oss-120b",
                messages=[Message(role="user", content=big_prompt)],
                max_tokens=2500,
                response_schema=CodeExplanation,
            )
        )

    assert json.loads(resp.content)["purpose"] == "Compacted explanation"
    assert len(seen_payloads) == 5
    # 1: initial (2500 + json_schema), 2: max_tokens=1800, 3: json_object + max_tokens=1200,
    # 4: max_tokens=1024, 5: compacted prompt
    assert seen_payloads[1]["max_tokens"] == 1800
    assert seen_payloads[2]["response_format"] == {"type": "json_object"}
    assert seen_payloads[3]["max_tokens"] == 1024
    assert len(seen_payloads[4]["messages"][0]["content"]) < len(big_prompt)


@pytest.mark.asyncio
async def test_explain_service_recovers_from_length_truncated_empty_content_and_oversized_context() -> None:
    captured_requests: list[LLMRequest] = []
    calls = 0

    class _Gateway:
        provider = SimpleNamespace(provider_name="groq", default_model="openai/gpt-oss-120b")

        async def generate(self, req: LLMRequest):
            nonlocal calls
            calls += 1
            captured_requests.append(req)
            if calls == 1:
                raise LLMValidationError(
                    "Groq response truncated at max_tokens before emitting JSON content.",
                    raw_response="",
                    provider="groq",
                )
            return SimpleNamespace(
                content=json.dumps(
                    {
                        "purpose": "Valid explanation on repair",
                        "inputs_and_outputs": "str -> str",
                    }
                )
            )

    svc = CodeExplanationService(llm_gateway=_Gateway())
    oversized_code = "def fn():\n    return 1\n" * 3000
    ctx = IntelligenceContext(
        target=TargetSnippet(
            file_path="src/big.py",
            content=oversized_code,
            start_line=1,
            end_line=6000,
            language="python",
        ),
        status=ContextStatus.OVERSIZED,
        total_tokens=15000,
        token_budget=4000,
    )
    req = ExplainCodeRequest(target=AnalysisTarget(type="file", path="src/big.py"))
    res = await svc.explain(uuid4(), req, context=ctx, code_content=oversized_code)

    assert res.purpose == "Valid explanation on repair"
    assert calls == 2
    assert len(captured_requests[0].messages[1].content) < 26_000


def test_groq_parse_response_length_truncated_empty_raises_validation_error() -> None:
    provider = GroqProvider(api_keys=["gsk_test_key_1"])
    with pytest.raises(LLMValidationError, match="truncated at max_tokens"):
        provider._parse_response(
            {
                "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 2500},
            },
            latency_ms=10.0,
            model="openai/gpt-oss-120b",
            schema=CodeExplanation,
        )


def test_default_ai_request_timeout_supports_reasoning_explanations() -> None:
    assert get_settings().ai_request_timeout_seconds >= 60.0
