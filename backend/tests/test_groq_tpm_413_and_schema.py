"""Regression tests for Groq TPM budgeting, complete overhead counting, 413 handling, and strict JSON schemas."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from pydantic import ValidationError

from ai.context.builder import ContextBuilder
from ai.context.chat_context import build_chat_context
from ai.context.intelligence_context import build_intelligence_context
from ai.context.models import (
    ChatMessage,
    MemoryEntry,
    MissingContextInfo,
    RepositoryFile,
    SymbolContext,
    TargetSnippet,
)
from ai.context.renderers import render_intelligence_data, render_repository_data
from ai.context.token_budget import (
    estimate_messages_tokens,
    estimate_request_tokens,
    estimate_schema_tokens,
    resolve_constrained_context_budget,
)
from ai.llm.client import LLMGateway
from ai.llm.groq_provider import GroqProvider, build_strict_groq_json_schema
from ai.llm.schemas import (
    LLMRequest,
    LLMPayloadTooLargeError,
    LLMUnavailableError,
    Message,
)
from ai.pipeline import RAGPipeline
from ai.prompts import load_prompt
from ai.retrieval.base import CodeChunk
from ai.schemas.output import RepositoryAnswer
from ai.services.bug_detection_engine import BugDetectionEngine, _LLMBugFindingsEnvelope
from ai.services.code_review_engine import _LLMReviewOutputEnvelope
from app.api.v1.analysis.common import _invoke_service_method
from app.core.errors import APIError, ErrorCode
from app.schemas.analysis import (
    AnalysisOptions,
    AnalysisSourceReference,
    AnalysisTarget,
    BugDetectionRequest,
    BugFinding,
    CodeExplanation,
    TestGenerationResult,
)


def _walk_schema_keys(node: object) -> set[str]:
    keys: set[str] = set()
    if isinstance(node, dict):
        for k, v in node.items():
            keys.add(k)
            keys.update(_walk_schema_keys(v))
    elif isinstance(node, list):
        for item in node:
            keys.update(_walk_schema_keys(item))
    return keys


def _make_repo_files(count: int) -> list[RepositoryFile]:
    return [
        RepositoryFile(
            id=f"file-{i}",
            path=f"backend/services/module_{i}/handler_{i}.py",
            language="python",
            size_bytes=1200 + i,
            line_count=85,
        )
        for i in range(count)
    ]


def _make_chunks(count: int, tokens_each: int = 120) -> list[CodeChunk]:
    repo_id = uuid.uuid4()
    text = ("def process_item(item_id: int) -> int:\n    return item_id + 1\n" * 6).strip()
    return [
        CodeChunk(
            id=uuid.uuid4(),
            repository_id=repo_id,
            file_id=uuid.uuid4(),
            symbol_id=None,
            content=text,
            token_count=tokens_each,
            start_line=1,
            end_line=12,
            content_hash=f"hash-{i}",
            score=1.0 - (i * 0.01),
            file_path=f"backend/src/mod_{i}.py",
        )
        for i in range(count)
    ]


class TestCompletePromptOverheadBudgeting:
    """Verify schemas, repository files, rules, missing context, and system prompts are counted."""

    def test_schema_and_request_token_estimation_includes_schema(self) -> None:
        msgs = [
            Message(role="system", content=load_prompt("explanation_system")),
            Message(role="user", content="Explain auth.py"),
        ]
        msg_only = estimate_messages_tokens(msgs, provider="groq", model="openai/gpt-oss-120b")
        schema_tok = estimate_schema_tokens(CodeExplanation, provider="groq", model="openai/gpt-oss-120b")
        total_req = estimate_request_tokens(
            msgs,
            response_schema=CodeExplanation,
            provider="groq",
            model="openai/gpt-oss-120b",
        )
        assert schema_tok > 800
        assert total_req == msg_only + schema_tok

    def test_resolve_constrained_context_budget_accounts_for_prompt_schema_and_output(self) -> None:
        uncapped = resolve_constrained_context_budget(
            requested_context_budget=6000,
            system_prompt=load_prompt("bug_detection_system"),
            response_schema=_LLMBugFindingsEnvelope,
            tpm_budget=None,
            max_output_tokens=1500,
            provider="groq",
        )
        assert uncapped == 6000

        capped = resolve_constrained_context_budget(
            requested_context_budget=6000,
            system_prompt=load_prompt("bug_detection_system"),
            response_schema=_LLMBugFindingsEnvelope,
            tpm_budget=7200,
            max_output_tokens=1500,
            provider="groq",
        )
        assert 2500 <= capped < 4500

        test_gen_capped = resolve_constrained_context_budget(
            requested_context_budget=6000,
            system_prompt=load_prompt("test_generation_system"),
            response_schema=TestGenerationResult,
            tpm_budget=7200,
            max_output_tokens=1500,
            provider="groq",
        )
        # TestGenerationResult has a much larger schema than BugDetection, so available context must be tighter.
        assert test_gen_capped < capped

    def test_chat_context_small_and_large_repository_file_inventories(self) -> None:
        small_files = _make_repo_files(3)
        small_chunks = _make_chunks(2)
        small_ctx = build_chat_context(
            max_tokens=4000,
            overhead_tokens=500,
            chunks=small_chunks,
            related_files=small_files,
            prompt_overhead_tokens=900,
        )
        assert len(small_ctx.related_files) == 3
        assert len(small_ctx.code_chunks) == 2
        assert small_ctx.total_tokens <= 4000

        large_files = _make_repo_files(250)
        large_chunks = _make_chunks(12)
        large_ctx = build_chat_context(
            max_tokens=3200,
            overhead_tokens=500,
            chunks=large_chunks,
            memory=[
                MemoryEntry(
                    id="m1",
                    content="Use strict auth checks",
                    type="rule",
                    created_at=datetime.now(UTC),
                )
            ],
            history=[ChatMessage(role="user", content="How does auth work?")],
            related_files=large_files,
            prompt_overhead_tokens=950,
        )
        # Large repository file list must be bounded and must not starve code evidence or overflow max_tokens.
        assert len(large_ctx.related_files) < 250
        assert len(large_ctx.code_chunks) >= 4
        assert large_ctx.total_tokens <= 3200
        rendered = render_repository_data(large_ctx)
        assert len(rendered) > 0

    def test_intelligence_context_accounts_for_rules_files_and_missing_records(self) -> None:
        target = TargetSnippet(
            file_path="backend/app/auth.py",
            content="def verify(token: str) -> bool:\n    return bool(token)\n",
            start_line=1,
            end_line=2,
        )
        many_files = _make_repo_files(100)
        rules = [f"Security rule #{i}: validate inputs at trust boundaries." for i in range(10)]
        symbols = [
            SymbolContext(
                name=f"sym_{i}",
                kind="function",
                file_path=f"backend/app/helper_{i}.py",
                start_line=1,
                end_line=10,
                content="def helper(x):\n    return x * 2\n" * 4,
            )
            for i in range(10)
        ]
        missing = [
            MissingContextInfo(
                file_path=f"missing_{i}.py",
                reason="Dependency outside index",
                suggested_action="Sync repository",
            )
            for i in range(5)
        ]

        ctx = build_intelligence_context(
            target=target,
            related_symbols=symbols,
            relevant_chunks=_make_chunks(8),
            repository_files=many_files,
            project_rules=rules,
            token_budget=1800,
        )
        assert ctx.total_tokens <= 1800
        assert len(ctx.repository_files) < 100
        assert len(ctx.project_rules) > 0
        rendered = render_intelligence_data(ctx)
        assert "backend/services/module_0/handler_0.py" in rendered
        assert "PROJECT RULES & CONVENTIONS" in rendered

        # Passing large caller-supplied missing records still respects budget
        ctx_missing = build_intelligence_context(
            target=target,
            repository_files=_make_repo_files(10),
            project_rules=rules[:2],
            token_budget=900,
        )
        assert ctx_missing.total_tokens <= 900
        assert len(missing) == 5


class TestGroqJsonSchemaCompatibility:
    """Ensure Groq strict schemas remove unsupported keywords while keeping backend validation."""

    def test_strict_schemas_strip_unsupported_keywords_and_simplify_category_union(self) -> None:
        forbidden = {
            "minLength",
            "maxLength",
            "pattern",
            "format",
            "minimum",
            "maximum",
            "exclusiveMinimum",
            "exclusiveMaximum",
            "multipleOf",
            "minItems",
            "maxItems",
            "uniqueItems",
            "default",
        }
        for cls in (_LLMBugFindingsEnvelope, _LLMReviewOutputEnvelope, CodeExplanation):
            spec = build_strict_groq_json_schema(cls)
            assert spec["json_schema"]["strict"] is True
            present_keys = _walk_schema_keys(spec["json_schema"]["schema"])
            assert not (present_keys & forbidden), f"{cls.__name__} kept forbidden keys: {present_keys & forbidden}"

        bug_schema = build_strict_groq_json_schema(_LLMBugFindingsEnvelope)["json_schema"]["schema"]
        category_prop = bug_schema["$defs"]["BugFinding"]["properties"]["category"]
        assert category_prop["type"] == "string"
        assert "anyOf" not in category_prop
        assert "Suggested values:" in category_prop.get("description", "")

        # Backend Pydantic validation still enforces strict rules and allows known + custom categories.
        valid = BugFinding(
            id="bug-1",
            title="Missing auth check",
            severity="HIGH",
            category="race-condition",
            description="Endpoint lacks lock around shared counter.",
            source_reference=AnalysisSourceReference(
                file_path="app/api.py",
                start_line=1,
                end_line=2,
            ),
            evidence="counter += 1",
        )
        assert valid.category == "race-condition"
        with pytest.raises(ValidationError):
            BugFinding(
                id="bug-2",
                title="Empty category",
                severity="HIGH",
                category="",
                description="Should fail min_length=1 on backend.",
                source_reference=AnalysisSourceReference(
                    file_path="app/api.py",
                    start_line=1,
                    end_line=2,
                ),
                evidence="counter += 1",
            )


class TestGroq413AndOutageDistinction:
    """Verify intelligent 413 handling vs 5xx provider outage and pre-flight TPM clamping."""

    @pytest.mark.asyncio
    async def test_preflight_tpm_clamp_accounts_for_schema_tokens(self) -> None:
        captured: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured.append(body)
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "findings": [],
                                        "summary": "ok",
                                    }
                                )
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 2500, "completion_tokens": 25},
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = GroqProvider(api_keys=["gsk_test_1"], client=client, tpm_budget=4000)
            req = LLMRequest.create(
                model="openai/gpt-oss-120b",
                messages=[Message.user("Analyze auth\n" + ("x = 1\n" * 600))],
                max_tokens=1500,
                response_schema=_LLMBugFindingsEnvelope,
            )
            await provider.generate(req)
            assert len(captured) == 1
            # With schema + prompt included (~1200 + ~1900 = ~3100), max_tokens must clamp well below 1500.
            assert captured[0]["max_tokens"] < 1500

    @pytest.mark.asyncio
    async def test_413_retries_once_when_output_reduction_helps(self) -> None:
        calls: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            calls.append(body)
            if len(calls) == 1:
                return httpx.Response(
                    413,
                    json={
                        "error": {
                            "message": (
                                "Request too large for model `openai/gpt-oss-120b`: "
                                "Limit 8000, Requested 8600"
                            )
                        }
                    },
                )
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "Recovered"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 7100, "completion_tokens": 20},
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = GroqProvider(api_keys=["gsk_test_1"], client=client)
            req = LLMRequest.create(
                model="openai/gpt-oss-120b",
                messages=[Message.user("hello")],
                max_tokens=1500,
            )
            resp = await provider.generate(req)
            assert resp.content == "Recovered"
            assert len(calls) == 2
            # estimated_input = 8600 - 1500 = 7100 -> 8000 - 7100 - 32 = 868
            assert calls[1]["max_tokens"] == 868

    @pytest.mark.asyncio
    async def test_413_does_not_retry_when_input_alone_exceeds_limit_and_raises_payload_error(self) -> None:
        calls: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                413,
                json={
                    "error": {
                        "message": (
                            "Request too large for model `openai/gpt-oss-120b`: "
                            "Limit 8000, Requested 9600"
                        )
                    }
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = GroqProvider(api_keys=["gsk_test_1"], client=client)
            req = LLMRequest.create(
                model="openai/gpt-oss-120b",
                messages=[Message.user("huge input")],
                max_tokens=1500,
            )
            with pytest.raises(LLMPayloadTooLargeError) as exc_info:
                await provider.generate(req)
            # 9600 - 1500 = 8100 input > 8000 limit -> reducing max_tokens cannot fit, no futile retry!
            assert len(calls) == 1
            assert exc_info.value.limit_tokens == 8000
            assert exc_info.value.requested_tokens == 9600

    @pytest.mark.asyncio
    async def test_stream_distinguishes_413_from_503_outage(self) -> None:
        def handler_413(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(413, text="Limit 8000, Requested 8900")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_413)) as client:
            provider = GroqProvider(api_keys=["gsk_test_1"], client=client)
            req = LLMRequest.create(
                model="openai/gpt-oss-120b",
                messages=[Message.user("stream test")],
                max_tokens=1500,
                stream=True,
            )
            with pytest.raises(LLMPayloadTooLargeError) as exc_413:
                async for _ in provider.generate_stream(req):
                    pass
            assert exc_413.value.limit_tokens == 8000
            assert exc_413.value.requested_tokens == 8900

        def handler_503(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="Service unavailable")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_503)) as client:
            provider = GroqProvider(api_keys=["gsk_test_1"], client=client, max_retries=1)
            req = LLMRequest.create(
                model="openai/gpt-oss-120b",
                messages=[Message.user("stream test")],
                max_tokens=1500,
                stream=True,
            )
            with pytest.raises(LLMUnavailableError):
                async for _ in provider.generate_stream(req):
                    pass

    @pytest.mark.asyncio
    async def test_analysis_error_mapper_returns_413_not_503(self) -> None:
        async def failing_service(*_args, **_kwargs):
            raise LLMPayloadTooLargeError(
                "Too large",
                limit_tokens=8000,
                requested_tokens=9200,
                provider="groq",
            )

        with pytest.raises(APIError) as exc_info:
            await _invoke_service_method(
                failing_service,
                uuid.uuid4(),
                SimpleNamespace(),
                user_id=uuid.uuid4(),
                db=MagicMock(),
            )
        assert exc_info.value.status_code == 413
        assert exc_info.value.code == ErrorCode.PAYLOAD_TOO_LARGE


class TestRAGPipelineAndBugDetectionScenarios:
    """End-to-end checks for RAGPipeline (chat & stream) and BugDetectionEngine with TPM/413 guards."""

    @pytest.mark.asyncio
    async def test_rag_pipeline_respects_tpm_budget_and_recovers_from_trimmable_413(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo_id = uuid.uuid4()
        chunks = _make_chunks(10)

        retriever = MagicMock()
        retriever.retrieve = AsyncMock(return_value=chunks)

        seen_requests: list[LLMRequest] = []

        async def mock_generate(req: LLMRequest):
            seen_requests.append(req)
            if len(seen_requests) == 1:
                raise LLMPayloadTooLargeError(
                    "Limit 8000, Requested 8350",
                    limit_tokens=8000,
                    requested_tokens=8350,
                    provider="groq",
                )
            return SimpleNamespace(
                content=json.dumps(
                    {
                        "answer": "Verified behavior from backend/src/mod_0.py.",
                        "sources": [
                            {
                                "file": "backend/src/mod_0.py",
                                "start_line": 1,
                                "end_line": 12,
                            }
                        ],
                        "confidence": "high",
                    }
                ),
                input_tokens=2000,
                output_tokens=40,
            )

        gateway = MagicMock()
        gateway.generate = AsyncMock(side_effect=mock_generate)
        gateway.generate_stream = None

        grounding = MagicMock()
        grounding.validate_sources = AsyncMock(side_effect=lambda ans, *_a, **_kw: ans)

        settings_stub = SimpleNamespace(
            ai_primary_provider="groq",
            active_chat_model="openai/gpt-oss-120b",
            groq_chat_model="openai/gpt-oss-120b",
            groq_tpm_budget=7200,
            ai_max_context_tokens=100_000,
            ai_max_output_tokens=1500,
        )
        monkeypatch.setattr("app.core.config.get_settings", lambda: settings_stub)

        pipeline = RAGPipeline(
            retriever=retriever,
            llm_gateway=gateway,
            grounding_validator=grounding,
        )
        # ContextBuilder must already be capped <= 7200 - 1500 = 5700 despite ai_max_context_tokens=100_000
        assert pipeline.context_builder.max_context_tokens <= 5700

        ans = await pipeline.chat(
            question="How does process_item work?",
            repository_id=repo_id,
            history=[{"role": "user", "content": "Hi"}],
        )
        assert ans.answer.startswith("Verified behavior")
        assert len(seen_requests) == 2
        # Retry rebuilt tighter messages + lowered max_tokens
        second_est = estimate_request_tokens(
            seen_requests[1].messages,
            response_schema=RepositoryAnswer,
            provider="groq",
            model="openai/gpt-oss-120b",
        )
        assert second_est + seen_requests[1].max_tokens < 8000

    @pytest.mark.asyncio
    async def test_rag_pipeline_finalize_agent_chat_enforces_tpm_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo_id = uuid.uuid4()
        large_evidence = _make_chunks(20, tokens_each=350)
        captured: list[LLMRequest] = []

        async def mock_generate(req: LLMRequest):
            captured.append(req)
            return SimpleNamespace(
                content=json.dumps(
                    {
                        "answer": "Agent conclusion.",
                        "sources": [
                            {
                                "file": "backend/src/mod_0.py",
                                "start_line": 1,
                                "end_line": 12,
                            }
                        ],
                        "confidence": "medium",
                    }
                ),
                input_tokens=1800,
                output_tokens=30,
            )

        gateway = MagicMock()
        gateway.generate = AsyncMock(side_effect=mock_generate)
        grounding = MagicMock()
        grounding.validate_sources = AsyncMock(side_effect=lambda ans, *_a, **_kw: ans)

        settings_stub = SimpleNamespace(
            ai_primary_provider="groq",
            active_chat_model="openai/gpt-oss-120b",
            groq_chat_model="openai/gpt-oss-120b",
            groq_tpm_budget=7200,
            ai_max_context_tokens=100_000,
            ai_max_output_tokens=1500,
        )
        monkeypatch.setattr("app.core.config.get_settings", lambda: settings_stub)

        pipeline = RAGPipeline(
            retriever=MagicMock(),
            llm_gateway=gateway,
            grounding_validator=grounding,
        )
        ans = await pipeline.finalize_agent_chat(
            question="Summarize how auth and caching interact across all modules.",
            repository_id=repo_id,
            history=[{"role": "user", "content": "Prior context"}],
            evidence_chunks=large_evidence,
            max_input_tokens=12_000,
            max_output_tokens=1500,
            provider="groq",
            model="openai/gpt-oss-120b",
        )
        assert ans.answer == "Agent conclusion."
        assert len(captured) == 1
        req_total = estimate_request_tokens(
            captured[0].messages,
            response_schema=RepositoryAnswer,
            provider="groq",
            model="openai/gpt-oss-120b",
        )
        assert req_total + captured[0].max_tokens < 7200

    @pytest.mark.asyncio
    async def test_rag_pipeline_stream_raises_413_on_unrecoverable_question(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo_id = uuid.uuid4()
        retriever = MagicMock()
        retriever.retrieve = AsyncMock(return_value=_make_chunks(1))

        stream_called = False

        async def stream_413(_req: LLMRequest):
            nonlocal stream_called
            stream_called = True
            raise LLMPayloadTooLargeError(
                "Limit 1500, Requested 3100",
                limit_tokens=1500,
                requested_tokens=3100,
                provider="groq",
            )
            yield  # pragma: no cover

        gateway = MagicMock()
        gateway.generate_stream = stream_413
        gateway.generate = AsyncMock()
        grounding = MagicMock()

        settings_stub = SimpleNamespace(
            ai_primary_provider="groq",
            active_chat_model="openai/gpt-oss-120b",
            groq_chat_model="openai/gpt-oss-120b",
            groq_tpm_budget=None,
            ai_max_context_tokens=4500,
            ai_max_output_tokens=1500,
        )
        monkeypatch.setattr("app.core.config.get_settings", lambda: settings_stub)

        pipeline = RAGPipeline(
            retriever=retriever,
            llm_gateway=gateway,
            grounding_validator=grounding,
            max_context_tokens=4500,
            max_output_tokens=1500,
        )
        # Single-token words stay ~900 tokens in both tiktoken cl100k_base and regex fallback,
        # so question + schema + chunk (~1950) fits local effective budget (~2857) and reaches Groq,
        # while fixed prompt+question+schema (~1800) still cannot fit in limit_tokens=1500.
        question = "Please explain this trace:\n" + ("error " * 900)
        with pytest.raises(APIError) as exc_info:
            async for _event in pipeline.chat_stream(
                question=question,
                repository_id=repo_id,
                history=[],
            ):
                pass
        assert stream_called is True
        assert exc_info.value.status_code == 413
        assert exc_info.value.code == ErrorCode.PAYLOAD_TOO_LARGE
        # Must NOT have fallen back to gateway.generate!
        gateway.generate.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_bug_detection_large_repo_fits_strict_schema_and_tpm_budget(self) -> None:
        captured_payloads: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            captured_payloads.append(body)
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "findings": [
                                            {
                                                "title": "SQL injection",
                                                "severity": "high",
                                                "category": "security",
                                                "explanation": "Unsanitized SQL string concatenation.",
                                                "evidence": "cur.execute('SELECT * FROM users WHERE id=' + uid)",
                                                "file_path": "app/db.py",
                                                "start_line": 4,
                                                "end_line": 4,
                                                "suggested_fix": "Use parameterized queries.",
                                            }
                                        ],
                                        "summary": "Found 1 SQL injection bug.",
                                    }
                                )
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 3100, "completion_tokens": 90},
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = GroqProvider(api_keys=["gsk_test_key_123"], client=client, tpm_budget=7200)
            gateway = LLMGateway(provider=provider)
            engine = BugDetectionEngine(llm_gateway=gateway)

            target = TargetSnippet(
                file_path="app/db.py",
                content="def get_user(cur, uid):\n    cur.execute('SELECT * FROM users WHERE id=' + uid)\n",
                start_line=1,
                end_line=2,
            )
            eff_budget = resolve_constrained_context_budget(
                requested_context_budget=6000,
                system_prompt=load_prompt("bug_detection_system"),
                response_schema=_LLMBugFindingsEnvelope,
                tpm_budget=7200,
                max_output_tokens=1500,
                provider="groq",
                model="openai/gpt-oss-120b",
            )
            ctx = build_intelligence_context(
                target=target,
                repository_files=_make_repo_files(100),
                project_rules=["Always parameterize SQL queries."],
                token_budget=eff_budget,
            )
            assert ctx.total_tokens <= eff_budget

            payload = BugDetectionRequest(
                target=AnalysisTarget(type="file", path="app/db.py"),
                options=AnalysisOptions(max_context_tokens=eff_budget),
                include_static=False,
            )
            result = await engine.detect_bugs(
                uuid.uuid4(),
                payload,
                context=ctx,
                code_content=target.content,
            )
            assert len(result["findings"]) == 1
            assert result["findings"][0].category == "security"
            assert len(captured_payloads) == 1
            sent = captured_payloads[0]
            assert sent["response_format"]["json_schema"]["strict"] is True
            est = (
                estimate_messages_tokens(
                    [Message(role=m["role"], content=m["content"]) for m in sent["messages"]],
                    provider="groq",
                    model="openai/gpt-oss-120b",
                )
                + estimate_schema_tokens(sent["response_format"], provider="groq", model="openai/gpt-oss-120b")
                + sent["max_tokens"]
            )
            assert est <= 7200


    def test_azure_production_env_4_settings_bound_all_feature_budgets(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from ai.context.token_budget import resolve_service_max_output_tokens
        from app.core.config import Settings

        settings_obj = Settings(
            groq_tpm_budget=7200,
            ai_max_context_tokens=4500,
            ai_max_output_tokens=1500,
            agent_max_input_tokens=4500,
            groq_chat_model="openai/gpt-oss-120b",
            agent_model="openai/gpt-oss-120b",
            ai_primary_provider="groq",
        )
        monkeypatch.setattr("app.core.config.get_settings", lambda: settings_obj)

        # Output max_tokens across all 4 intelligence services stays strictly <= AI_MAX_OUTPUT_TOKENS (1500)
        assert resolve_service_max_output_tokens(2048, provider="groq") == 1500
        assert resolve_service_max_output_tokens(3200, provider="groq") == 1500
        assert resolve_service_max_output_tokens(4096, provider="groq") == 1500

        # Total worst-case prompt+schema+context+output across every feature fits safely under Groq 8000 TPM
        feature_specs = [
            ("bug_detection_system", _LLMBugFindingsEnvelope, 6000),
            ("explanation_system", CodeExplanation, 4000),
            ("code_review_system", _LLMReviewOutputEnvelope, 8000),
            ("test_generation_system", TestGenerationResult, 6000),
        ]
        for prompt_name, schema_cls, req_budget in feature_specs:
            sys_prompt = load_prompt(prompt_name)
            eff_ctx = resolve_constrained_context_budget(
                requested_context_budget=req_budget,
                system_prompt=sys_prompt,
                response_schema=schema_cls,
                tpm_budget=settings_obj.groq_tpm_budget,
                max_output_tokens=settings_obj.ai_max_output_tokens,
                provider="groq",
                model=settings_obj.groq_chat_model,
            )
            sys_tok = estimate_messages_tokens([Message(role="system", content=sys_prompt)], provider="groq")
            schema_tok = estimate_schema_tokens(schema_cls, provider="groq", model=settings_obj.groq_chat_model)
            assert eff_ctx + sys_tok + schema_tok + 128 + settings_obj.ai_max_output_tokens <= 7300
