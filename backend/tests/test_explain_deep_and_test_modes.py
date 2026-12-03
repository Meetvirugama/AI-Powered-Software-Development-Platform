"""Regression tests for deep code explanation and test generation modes (targeted, full_repository, change_based)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ai.context.models import ContextStatus, IntelligenceContext, TargetSnippet
from ai.context.token_budget import estimate_schema_tokens
from ai.llm.groq_provider import GroqProvider, build_strict_groq_json_schema
from ai.llm.schemas import LLMRequest, LLMValidationError
from ai.services.explanation_service import (
    CodeExplanationService,
    LLMCodeExplanationOutput,
)
from ai.services.test_generation_service import (
    LLMTestGenerationOutput,
    TestGenerationService,
)
from app.api.v1.analysis.tests import _is_testable_code_path, _pick_primary_testable_file
from app.schemas.analysis import (
    AnalysisTarget,
    ExplainCodeRequest,
    TestGenerationRequest,
)


def test_lean_llm_schemas_are_strict_and_compact() -> None:
    test_spec = build_strict_groq_json_schema(LLMTestGenerationOutput)
    assert test_spec["type"] == "json_schema"
    assert test_spec["json_schema"]["strict"] is True
    test_tokens = estimate_schema_tokens(
        LLMTestGenerationOutput, provider="groq", model="openai/gpt-oss-120b"
    )
    assert test_tokens < 900

    explain_spec = build_strict_groq_json_schema(LLMCodeExplanationOutput)
    assert explain_spec["type"] == "json_schema"
    assert explain_spec["json_schema"]["strict"] is True
    props = explain_spec["json_schema"]["schema"]["properties"]
    assert "has_redacted_content" not in props
    assert "call_graph_depth_expanded" not in props


def test_groq_parse_response_does_not_substitute_non_json_reasoning_on_length_truncation() -> None:
    provider = GroqProvider(api_keys=["gsk_test_key_1"])
    with pytest.raises(LLMValidationError, match="truncated at max_tokens") as exc_info:
        provider._parse_response(
            {
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "reasoning": "Let me analyze the entire file step by step before writing JSON...",
                        },
                        "finish_reason": "length",
                    }
                ],
                "usage": {"prompt_tokens": 200, "completion_tokens": 3200},
            },
            latency_ms=12.0,
            model="openai/gpt-oss-120b",
            schema=LLMCodeExplanationOutput,
        )
    assert exc_info.value.raw_response == ""


@pytest.mark.asyncio
async def test_explain_deep_mode_uses_lean_schema_and_recovers_from_truncation() -> None:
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
                    "Response is not valid JSON: Unterminated string starting at: line 1",
                    raw_response='{"purpose": "Deep analysis", "detailed_explanation": "' + ("x" * 3000),
                    provider="groq",
                )
            return SimpleNamespace(
                content=json.dumps(
                    {
                        "purpose": "Deep architectural explanation of payment processor.",
                        "detailed_explanation": "Validates idempotency keys and commits ledger entries.",
                        "logic_flow": ["Validate payload (L1-L5)", "Write ledger entry (L6-L12)"],
                        "execution_flow": ["API -> process_payment -> LedgerRepo.save"],
                        "inputs_and_outputs": "Accepts PaymentRequest, returns PaymentReceipt.",
                        "confidence": "high",
                    }
                )
            )

    svc = CodeExplanationService(llm_gateway=_Gateway())
    ctx = IntelligenceContext(
        target=TargetSnippet(
            file_path="src/payments.py",
            content="def process_payment(req):\n    return {'ok': True}\n",
            start_line=1,
            end_line=2,
            language="python",
        ),
        total_tokens=200,
        token_budget=4000,
    )
    req = ExplainCodeRequest(
        target=AnalysisTarget(type="file", path="src/payments.py"),
        explanation_level="deep_technical",
        depth_mode="deep",
        explain_at_depth=True,
    )
    res = await svc.explain(uuid4(), req, context=ctx)

    assert calls == 2
    assert captured_requests[0].response_schema is LLMCodeExplanationOutput
    assert res.call_graph_depth_expanded is True
    assert "Deep architectural explanation" in res.purpose
    # Truncation retry must not echo the 3000-char broken assistant JSON
    assert all(len(m.content) < 2000 for m in captured_requests[1].messages[2:])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,expected_marker",
    [
        ("targeted", "GENERATION MODE: TARGETED"),
        ("full_repository", "GENERATION MODE: FULL REPOSITORY"),
        ("change_based", "GENERATION MODE: CHANGE-BASED"),
    ],
)
async def test_test_generation_modes_wire_prompt_schema_and_metadata(
    mode: str, expected_marker: str
) -> None:
    captured_requests: list[LLMRequest] = []

    class _Gateway:
        provider = SimpleNamespace(provider_name="groq", default_model="openai/gpt-oss-120b")

        async def generate(self, req: LLMRequest):
            captured_requests.append(req)
            return SimpleNamespace(
                content=json.dumps(
                    {
                        "detected_framework": "pytest",
                        "proposed_test_path": "tests/test_billing.py",
                        "test_content": "def test_charge():\n    assert 1 + 1 == 2\n",
                        "covered_scenarios": [
                            {
                                "name": "test_charge",
                                "category": "normal",
                                "description": "Verifies happy path billing charge",
                            }
                        ],
                        "assumptions_and_warnings": [],
                        "syntax_valid": True,
                        "validation_errors": [],
                        "sources": [
                            {"file_path": "src/billing.py", "start_line": 1, "end_line": 10}
                        ],
                    }
                )
            )

    svc = TestGenerationService(llm_gateway=_Gateway())
    payload = TestGenerationRequest(
        target=AnalysisTarget(type="file", path="src/billing.py"),
        generation_mode=mode,  # type: ignore[arg-type]
        changed_files=["src/billing.py", "src/tax.py"] if mode == "change_based" else [],
    )
    res = await svc.generate_tests(
        uuid4(),
        payload,
        code_content="def charge(amount):\n    return amount\n",
        detected_framework="pytest",
        proposed_test_path="tests/test_billing.py",
        additional_file_contexts={"src/tax.py": "def calc_tax(x):\n    return x * 0.1\n"}
        if mode != "targeted"
        else {},
        analyzed_files=["src/billing.py", "src/tax.py"] if mode != "targeted" else ["src/billing.py"],
    )

    assert len(captured_requests) == 1
    assert captured_requests[0].response_schema is LLMTestGenerationOutput
    user_msg = captured_requests[0].messages[1].content
    assert expected_marker in user_msg
    if mode != "targeted":
        assert "src/tax.py" in user_msg
    assert res.generation_mode == mode
    assert res.syntax_valid is True
    assert "src/billing.py" in res.analyzed_files


def test_pick_primary_testable_file_skips_static_and_test_files() -> None:
    assert _is_testable_code_path("README.md") is False
    assert _is_testable_code_path("backend/app/service.py") is True
    picked = _pick_primary_testable_file(
        ["README.md", "package.json", "tests/test_app.py", "src/app.py", "src/utils.ts"]
    )
    assert picked == "src/app.py"
    picked_js = _pick_primary_testable_file(
        ["README.md", "src/app.py", "src/utils.ts"], requested_framework="jest"
    )
    assert picked_js == "src/utils.ts"
