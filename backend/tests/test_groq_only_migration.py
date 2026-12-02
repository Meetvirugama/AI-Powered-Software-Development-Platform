"""End-to-end & unit regression suite for Groq-only LLM + Jina-only embeddings architecture."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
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
        captured_reqs: list[LLMRequest] = []

        class _RecordingGateway:
            provider = SimpleNamespace(provider_name="groq", default_model="openai/gpt-oss-120b")

            async def generate(self, req: LLMRequest):
                captured_reqs.append(req)
                user_msg = req.messages[-1].content
                if "CodeExplanation" in req.messages[0].content or "EXPLANATION TARGET" in user_msg:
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
                elif "BugDetection" in str(req.response_schema) or "findings" in str(
                    req.response_schema
                ):
                    payload = {"findings": [], "missing_context": []}
                elif "TestGenerationResult" in str(req.response_schema):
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
                else:
                    payload = {
                        "edits": [{"file": "src/big.py", "search": "x = 1", "replace": "x = 2"}],
                        "explanation": "Update x",
                    }
                return SimpleNamespace(
                    content=json.dumps(payload),
                    model="openai/gpt-oss-120b",
                    provider="groq",
                    input_tokens=4500,
                    output_tokens=200,
                )

        gw = _RecordingGateway()
        large_code = "\n".join(f"def fn_{i}(val):\n    return val + {i}" for i in range(600))
        assert len(large_code) > 15_000  # ~4000+ tokens

        repo_id = uuid4()
        explain_svc = CodeExplanationService(llm_gateway=gw)
        await explain_svc.explain(
            repo_id,
            ExplainCodeRequest(target=AnalysisTarget(type="file", path="src/big.py")),
            code_content=large_code,
        )
        assert len(captured_reqs[-1].messages[-1].content) > 14_000

        bug_svc = BugDetectionEngine(llm_gateway=gw)
        await bug_svc.detect_bugs(
            repo_id,
            BugDetectionRequest(target=AnalysisTarget(type="file", path="src/big.py")),
            code_content=large_code,
        )
        assert captured_reqs[-1].max_tokens == 2048

        test_svc = TestGenerationService(llm_gateway=gw)
        await test_svc.generate_tests(
            repo_id,
            TestGenerationRequest(target=AnalysisTarget(type="file", path="src/big.py")),
            code_content=large_code,
        )
        assert captured_reqs[-1].max_tokens == 4096

        edit_synth = EditSynthesizer(llm_gateway=gw)
        assert edit_synth._resolve_model() == "openai/gpt-oss-120b"
        repair_synth = LLMRepairSynthesizer(llm_gateway=gw)
        assert repair_synth._resolve_model() == "openai/gpt-oss-120b"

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
