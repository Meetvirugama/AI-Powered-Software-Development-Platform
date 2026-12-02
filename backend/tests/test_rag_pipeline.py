"""
Integration tests for Day 7 — RAGPipeline (full end-to-end flow).
Owner: Meet — W1-12

Tests cover the complete pipeline:
    retrieval → context builder → prompt builder → LLM → grounding validation

Test plan:
    RAGPipeline.chat — happy path:
        1.  test_chat_returns_repository_answer              — returns RepositoryAnswer
        2.  test_chat_uses_context_builder                   — ContextBuilder.build() called
        3.  test_chat_uses_prompt_builder                    — PromptBuilder.build_chat_prompt() called
        4.  test_chat_uses_grounding_validator               — GroundingValidator.validate_sources() called
        5.  test_chat_passes_question_to_retriever           — retriever called with question
        6.  test_chat_passes_repository_id_to_retriever      — retriever scoped to repo_id
        7.  test_chat_history_normalised_from_dicts          — plain dict history accepted
        8.  test_chat_with_memory_entries                    — memory forwarded to context builder

    RAGPipeline.chat — zero retrieval:
        9.  test_zero_results_returns_low_confidence         — confidence=low
        10. test_zero_results_answer_mentions_no_code        — answer contains "no relevant code"
        11. test_zero_results_sources_empty                  — sources=[]
        12. test_zero_results_does_not_call_llm              — LLM not called when no chunks

    RAGPipeline.chat — error handling:
        13. test_llm_timeout_raises_api_error_503            — LLMTimeoutError → APIError 503
        14. test_llm_unavailable_raises_api_error_503        — LLMUnavailableError → APIError 503
        15. test_timeout_error_is_retryable                  — retryable=True on timeout
        16. test_unavailable_error_is_retryable              — retryable=True on unavailable

    RAGPipeline.chat — JSON repair loop:
        17. test_repair_loop_succeeds_on_second_attempt      — bad JSON → retry → valid JSON
        18. test_repair_loop_calls_llm_twice                 — exactly 2 LLM calls on repair
        19. test_repair_loop_exhausted_raises_api_error      — both attempts fail → APIError 500
        20. test_markdown_fences_stripped_from_response      — ```json … ``` code fence removed

    RAGPipeline._normalise_history:
        21. test_normalise_dict_history                      — dicts → ChatMessage
        22. test_normalise_chat_message_history              — ChatMessage objects pass through
        23. test_normalise_mixed_history                     — mixed list accepted

    RAGPipeline._retrieve:
        24. test_retrieve_no_retriever_returns_empty         — None retriever → []
        25. test_retrieve_exception_returns_empty            — retriever exception → [] (no crash)

    Acceptance test (Week 1 spec):
        26. test_acceptance_authentication_question          — "Where is authentication?" → grounded answer

Run with:
    pytest backend/tests/test_rag_pipeline.py -v
"""

from __future__ import annotations

import json
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from ai.context.builder import AgentContext, ChatMessage, ContextBuilder, MemoryEntry
from ai.llm.schemas import (
    LLMRateLimitError,
    LLMResponse,
    LLMTimeoutError,
    LLMUnavailableError,
    Message,
)
from ai.pipeline import RAGPipeline
from ai.retrieval.base import CodeChunk
from ai.schemas.grounding import GroundingValidator
from ai.schemas.output import RepositoryAnswer
from ai.schemas.prompt_builder import PromptBuilder
from app.core.errors import APIError, ErrorCode

# ===========================================================================
# Fixtures / factories
# ===========================================================================


def _make_chunk(
    file_path: str = "src/auth/service.py",
    content: str = "def authenticate(user, pw):\n    ...",
    start_line: int = 10,
    end_line: int = 20,
    score: float = 0.95,
) -> CodeChunk:
    return CodeChunk(
        id=uuid.uuid4(),
        repository_id=uuid.uuid4(),
        file_id=uuid.uuid4(),
        symbol_id=None,
        content=content,
        token_count=len(content.split()),
        start_line=start_line,
        end_line=end_line,
        content_hash="deadbeef",
        score=score,
        file_path=file_path,
    )


def _make_llm_response(
    answer: str = "Authentication is handled in AuthService.",
    sources: list[dict] | None = None,
    confidence: str = "high",
    model: str = "gpt-4o",
) -> MagicMock:
    """Build a mock LLMResponse whose `.content` is valid RepositoryAnswer JSON."""
    if sources is None:
        sources = [
            {
                "file": "src/auth/service.py",
                "start_line": 10,
                "end_line": 20,
                "symbol": "AuthService",
            }
        ]
    payload = json.dumps(
        {"answer": answer, "sources": sources, "confidence": confidence}
    )
    mock = MagicMock(spec=LLMResponse)
    mock.content = payload
    mock.model = model
    mock.input_tokens = 512
    mock.output_tokens = 128
    mock.latency_ms = 350.0
    return mock


def _make_memory(
    id: str = "mem-1",
    content: str = "Use JWT for all authentication tokens.",
    type: str = "architecture",
    created_at: str = "2024-06-01T00:00:00Z",
) -> MemoryEntry:
    return MemoryEntry(id=id, content=content, type=type, created_at=created_at)


def _make_pipeline(
    *,
    chunks: list[CodeChunk] | None = None,
    llm_response: Any = None,
    no_retriever: bool = False,
    no_llm: bool = False,
) -> tuple[RAGPipeline, AsyncMock, AsyncMock]:
    """
    Build a fully-mocked RAGPipeline for testing.

    Returns (pipeline, mock_retriever, mock_llm).
    """
    # Mock retriever
    mock_retriever = AsyncMock()
    mock_retriever.retrieve.return_value = chunks if chunks is not None else [_make_chunk()]

    # Mock LLM gateway
    mock_llm = AsyncMock()
    if llm_response is not None:
        mock_llm.generate.return_value = llm_response
    else:
        mock_llm.generate.return_value = _make_llm_response()

    pipeline = RAGPipeline(
        retriever=None if no_retriever else mock_retriever,
        llm_gateway=None if no_llm else mock_llm,
    )
    return pipeline, mock_retriever, mock_llm


# ===========================================================================
# 1–8: Happy path
# ===========================================================================


class TestChatHappyPath:
    @pytest.mark.asyncio
    async def test_chat_returns_repository_answer(self):
        pipeline, _, _ = _make_pipeline()
        result = await pipeline.chat("Where is auth?", uuid.uuid4(), [])
        assert isinstance(result, RepositoryAnswer)

    @pytest.mark.asyncio
    async def test_chat_uses_context_builder(self):
        chunks = [_make_chunk()]
        pipeline, _mock_retriever, _ = _make_pipeline(chunks=chunks)

        mock_cb = MagicMock(spec=ContextBuilder)
        mock_cb.build.return_value = AgentContext(
            code_chunks=chunks, total_tokens=500
        )
        mock_cb.render_repository_data.return_value = "REPOSITORY DATA:\n..."
        pipeline.context_builder = mock_cb

        await pipeline.chat("test question", uuid.uuid4(), [])
        mock_cb.build.assert_called_once()

    @pytest.mark.asyncio
    async def test_chat_uses_prompt_builder(self):
        pipeline, _, _ = _make_pipeline()

        mock_pb = MagicMock(spec=PromptBuilder)
        mock_pb.build_chat_prompt.return_value = [
            Message(role="system", content="sys"),
            Message(role="user", content="user"),
        ]
        pipeline.prompt_builder = mock_pb

        await pipeline.chat("test question", uuid.uuid4(), [])
        mock_pb.build_chat_prompt.assert_called_once()

    @pytest.mark.asyncio
    async def test_chat_uses_grounding_validator(self):
        pipeline, _, _ = _make_pipeline()

        mock_gv = AsyncMock(spec=GroundingValidator)
        raw_answer = RepositoryAnswer(
            answer="Auth is in service.py", sources=[], confidence="high"
        )
        mock_gv.validate_sources.return_value = raw_answer
        pipeline.grounding_validator = mock_gv

        await pipeline.chat("Where is auth?", uuid.uuid4(), [])
        mock_gv.validate_sources.assert_called_once()

    @pytest.mark.asyncio
    async def test_chat_passes_question_to_retriever(self):
        pipeline, mock_retriever, _ = _make_pipeline()
        question = "Where is JWT validation?"
        await pipeline.chat(question, uuid.uuid4(), [])
        call_kwargs = mock_retriever.retrieve.call_args
        assert call_kwargs.kwargs.get("query") == question or (
            call_kwargs.args and call_kwargs.args[0] == question
        )

    @pytest.mark.asyncio
    async def test_chat_passes_repository_id_to_retriever(self):
        pipeline, mock_retriever, _ = _make_pipeline()
        repo_id = uuid.uuid4()
        await pipeline.chat("question", repo_id, [])
        call_kwargs = mock_retriever.retrieve.call_args
        assert call_kwargs.kwargs.get("repository_id") == repo_id or (
            len(call_kwargs.args) > 1 and call_kwargs.args[1] == repo_id
        )

    @pytest.mark.asyncio
    async def test_chat_history_normalised_from_dicts(self):
        pipeline, _, _ = _make_pipeline()

        mock_cb = MagicMock(spec=ContextBuilder)
        mock_cb.build.return_value = AgentContext(
            code_chunks=[_make_chunk()], total_tokens=100
        )
        mock_cb.render_repository_data.return_value = "data"
        pipeline.context_builder = mock_cb

        dict_history = [
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi there"},
        ]
        await pipeline.chat("follow-up", uuid.uuid4(), dict_history)

        build_call = mock_cb.build.call_args
        history_arg = build_call.kwargs.get("history") or (
            build_call.args[2] if len(build_call.args) > 2 else []
        )
        assert all(isinstance(m, ChatMessage) for m in history_arg)
        assert len(history_arg) == 2

    @pytest.mark.asyncio
    async def test_chat_with_memory_entries(self):
        pipeline, _, _ = _make_pipeline()
        memory = [_make_memory()]

        mock_cb = MagicMock(spec=ContextBuilder)
        mock_cb.build.return_value = AgentContext(
            code_chunks=[_make_chunk()], total_tokens=100
        )
        mock_cb.render_repository_data.return_value = "data"
        pipeline.context_builder = mock_cb

        await pipeline.chat("question", uuid.uuid4(), [], memory=memory)

        build_call = mock_cb.build.call_args
        memory_arg = build_call.kwargs.get("memory") or (
            build_call.args[1] if len(build_call.args) > 1 else []
        )
        assert memory_arg == memory


# ===========================================================================
# 9–12: Zero retrieval
# ===========================================================================


class TestZeroRetrieval:
    @pytest.mark.asyncio
    async def test_zero_results_returns_low_confidence(self):
        pipeline, _, _ = _make_pipeline(chunks=[])
        result = await pipeline.chat("question", uuid.uuid4(), [])
        assert result.confidence == "low"

    @pytest.mark.asyncio
    async def test_zero_results_answer_mentions_no_code(self):
        pipeline, _, _ = _make_pipeline(chunks=[])
        result = await pipeline.chat("question", uuid.uuid4(), [])
        assert "no relevant code" in result.answer.lower()

    @pytest.mark.asyncio
    async def test_zero_results_sources_empty(self):
        pipeline, _, _ = _make_pipeline(chunks=[])
        result = await pipeline.chat("question", uuid.uuid4(), [])
        assert result.sources == []

    @pytest.mark.asyncio
    async def test_zero_results_does_not_call_llm(self):
        pipeline, _, mock_llm = _make_pipeline(chunks=[])
        await pipeline.chat("question", uuid.uuid4(), [])
        mock_llm.generate.assert_not_called()


# ===========================================================================
# 13–16: Error handling
# ===========================================================================


class TestErrorHandling:
    @pytest.mark.asyncio
    async def test_llm_timeout_raises_api_error_503(self):
        pipeline, _, mock_llm = _make_pipeline()
        mock_llm.generate.side_effect = LLMTimeoutError()
        with pytest.raises(APIError) as exc_info:
            await pipeline.chat("question", uuid.uuid4(), [])
        assert exc_info.value.code == ErrorCode.SERVICE_UNAVAILABLE

    @pytest.mark.asyncio
    async def test_llm_unavailable_raises_api_error_503(self):
        pipeline, _, mock_llm = _make_pipeline()
        mock_llm.generate.side_effect = LLMUnavailableError("Server down")
        with pytest.raises(APIError) as exc_info:
            await pipeline.chat("question", uuid.uuid4(), [])
        assert exc_info.value.code == ErrorCode.SERVICE_UNAVAILABLE

    @pytest.mark.asyncio
    async def test_timeout_error_is_retryable(self):
        pipeline, _, mock_llm = _make_pipeline()
        mock_llm.generate.side_effect = LLMTimeoutError()
        with pytest.raises(APIError) as exc_info:
            await pipeline.chat("question", uuid.uuid4(), [])
        assert exc_info.value.retryable is True

    @pytest.mark.asyncio
    async def test_unavailable_error_is_retryable(self):
        pipeline, _, mock_llm = _make_pipeline()
        mock_llm.generate.side_effect = LLMUnavailableError()
        with pytest.raises(APIError) as exc_info:
            await pipeline.chat("question", uuid.uuid4(), [])
        assert exc_info.value.retryable is True


# ===========================================================================
# 17–20: JSON repair loop
# ===========================================================================


class TestJsonRepairLoop:
    @pytest.mark.asyncio
    async def test_repair_loop_succeeds_on_second_attempt(self):
        pipeline, _, mock_llm = _make_pipeline(no_llm=True)
        pipeline.llm = mock_llm
        mock_gv = AsyncMock(spec=GroundingValidator)
        mock_gv.validate_sources.side_effect = lambda ans, repo_id, **kwargs: ans
        pipeline.grounding_validator = mock_gv

        # First call returns broken JSON, second returns valid JSON
        bad_response = MagicMock()
        bad_response.content = "{ invalid json !!!"
        good_response = _make_llm_response(
            answer="Auth is in service.py",
            sources=[{"file": "src/auth/service.py", "start_line": 10, "end_line": 20}],
        )
        mock_llm.generate.side_effect = [bad_response, good_response]

        result = await pipeline.chat("question", uuid.uuid4(), [])
        assert isinstance(result, RepositoryAnswer)
        assert result.answer == "Auth is in service.py"

    @pytest.mark.asyncio
    async def test_repair_loop_calls_llm_twice(self):
        pipeline, _, mock_llm = _make_pipeline(no_llm=True)
        pipeline.llm = mock_llm

        bad_response = MagicMock()
        bad_response.content = "not json at all"
        good_response = MagicMock()
        good_response.content = json.dumps(
            {"answer": "answer", "sources": [], "confidence": "medium"}
        )
        mock_llm.generate.side_effect = [bad_response, good_response]

        await pipeline.chat("question", uuid.uuid4(), [])
        assert mock_llm.generate.call_count == 2

    @pytest.mark.asyncio
    async def test_repair_loop_exhausted_raises_api_error(self):
        pipeline, _, mock_llm = _make_pipeline(no_llm=True)
        pipeline.llm = mock_llm

        # Both attempts return broken JSON
        bad = MagicMock()
        bad.content = "still broken JSON!!!"
        mock_llm.generate.return_value = bad

        with pytest.raises(APIError) as exc_info:
            await pipeline.chat("question", uuid.uuid4(), [])
        assert exc_info.value.code == ErrorCode.INTERNAL_SERVER_ERROR

    @pytest.mark.asyncio
    async def test_markdown_fences_stripped_from_response(self):
        pipeline, _, mock_llm = _make_pipeline(no_llm=True)
        pipeline.llm = mock_llm
        mock_gv = AsyncMock(spec=GroundingValidator)
        mock_gv.validate_sources.side_effect = lambda ans, repo_id, **kwargs: ans
        pipeline.grounding_validator = mock_gv

        inner_json = json.dumps(
            {
                "answer": "Auth is here",
                "sources": [{"file": "src/auth/service.py", "start_line": 10, "end_line": 20}],
                "confidence": "high",
            }
        )
        fenced_response = MagicMock()
        fenced_response.content = f"```json\n{inner_json}\n```"
        mock_llm.generate.return_value = fenced_response

        result = await pipeline.chat("question", uuid.uuid4(), [])
        assert result.answer == "Auth is here"


# ===========================================================================
# 21–23: _normalise_history
# ===========================================================================


class TestNormaliseHistory:
    def test_normalise_dict_history(self):
        raw = [{"role": "user", "content": "Hello"}, {"role": "assistant", "content": "Hi"}]
        result = RAGPipeline._normalise_history(raw)
        assert len(result) == 2
        assert all(isinstance(m, ChatMessage) for m in result)
        assert result[0].role == "user"
        assert result[1].role == "assistant"

    def test_normalise_chat_message_history(self):
        messages = [ChatMessage(role="user", content="Q"), ChatMessage(role="assistant", content="A")]
        result = RAGPipeline._normalise_history(messages)
        assert result == messages

    def test_normalise_mixed_history(self):
        mixed = [
            ChatMessage(role="user", content="First"),
            {"role": "assistant", "content": "Second"},
        ]
        result = RAGPipeline._normalise_history(mixed)
        assert len(result) == 2
        assert all(isinstance(m, ChatMessage) for m in result)


# ===========================================================================
# 24–25: _retrieve
# ===========================================================================


class TestRetrieve:
    @pytest.mark.asyncio
    async def test_retrieve_no_retriever_returns_empty(self):
        pipeline = RAGPipeline(retriever=None)
        result = await pipeline._retrieve("query", uuid.uuid4())
        assert result == []

    @pytest.mark.asyncio
    async def test_retrieve_exception_raises_retryable_503(self):
        """B-08: Retriever errors raise retryable 503 APIError rather than masquerading as empty results."""
        from app.core.errors import APIError
        mock_retriever = AsyncMock()
        mock_retriever.retrieve.side_effect = ConnectionError("DB down")
        pipeline = RAGPipeline(retriever=mock_retriever)

        with pytest.raises(APIError) as exc_info:
            await pipeline._retrieve("query", uuid.uuid4())
        assert exc_info.value.status_code == 503
        assert exc_info.value.retryable is True

    @pytest.mark.asyncio
    async def test_retrieve_zero_matches_returns_empty_list(self):
        """B-08: When retriever runs without error but finds 0 matches, return legitimate empty list."""
        mock_retriever = AsyncMock()
        mock_retriever.retrieve.return_value = []
        pipeline = RAGPipeline(retriever=mock_retriever)

        result = await pipeline._retrieve("query", uuid.uuid4())
        assert result == []


# ===========================================================================
# 26: Acceptance test (Week 1 spec)
# ===========================================================================


class TestAcceptance:
    """
    Acceptance test from week1.md Day 7:

        Ask: "Where is authentication implemented?"
        Expected: RepositoryAnswer with file + line sources.
    """

    @pytest.mark.asyncio
    async def test_acceptance_authentication_question(self):
        """
        End-to-end pipeline smoke test using mocked dependencies.

        Verifies that:
        1. The pipeline accepts the canonical question from the spec.
        2. The response is a RepositoryAnswer with a non-empty answer.
        3. At least one source is returned.
        4. The source points to an auth-related file.
        """
        # Simulate a repository with an auth file indexed
        auth_chunk = _make_chunk(
            file_path="src/auth/service.py",
            content=(
                "class AuthService:\n"
                "    def authenticate(self, user, password):\n"
                "        token = generate_jwt(user)\n"
                "        return token\n"
            ),
            start_line=20,
            end_line=48,
        )

        expected_answer = (
            "Authentication is handled in the AuthService class (src/auth/service.py, "
            "lines 20–48). The class manages JWT token generation and validation."
        )
        llm_response = _make_llm_response(
            answer=expected_answer,
            sources=[
                {
                    "file": "src/auth/service.py",
                    "start_line": 20,
                    "end_line": 48,
                    "symbol": "AuthService",
                }
            ],
            confidence="high",
        )

        mock_retriever = AsyncMock()
        mock_retriever.retrieve.return_value = [auth_chunk]

        mock_llm = AsyncMock()
        mock_llm.generate.return_value = llm_response

        mock_gv = AsyncMock(spec=GroundingValidator)
        mock_gv.validate_sources.side_effect = lambda ans, repo_id: ans

        pipeline = RAGPipeline(
            retriever=mock_retriever,
            llm_gateway=mock_llm,
            grounding_validator=mock_gv,
        )

        answer = await pipeline.chat(
            question="Where is authentication implemented?",
            repository_id=uuid.uuid4(),
            history=[],
        )

        # Verify structure
        assert isinstance(answer, RepositoryAnswer)
        assert len(answer.answer) > 0
        assert len(answer.sources) > 0

        # Verify source points to auth file
        source_files = [s.file for s in answer.sources]
        assert any("auth" in f for f in source_files), (
            f"Expected an auth-related source, got: {source_files}"
        )

        # Verify confidence is not low for a well-retrieved answer
        assert answer.confidence in ("high", "medium"), (
            f"Expected high or medium confidence, got: {answer.confidence}"
        )


# ===========================================================================
# 27–34: SDE-3 Enterprise Capabilities
# ===========================================================================


class TestSDE3PipelineEnhancements:
    @pytest.mark.asyncio
    async def test_chat_blank_question_returns_early(self):
        pipeline, mock_retriever, mock_llm = _make_pipeline()
        result = await pipeline.chat("   ", uuid.uuid4(), [])
        assert isinstance(result, RepositoryAnswer)
        assert result.confidence == "low"
        assert "valid question" in result.answer.lower()
        mock_retriever.retrieve.assert_not_called()
        mock_llm.generate.assert_not_called()

    @pytest.mark.asyncio
    async def test_chat_string_repository_id_coerced(self):
        pipeline, mock_retriever, _ = _make_pipeline()
        repo_str = "12345678-1234-5678-1234-567812345678"
        await pipeline.chat("question", repo_str, [])
        call_kwargs = mock_retriever.retrieve.call_args
        assert call_kwargs.kwargs.get("repository_id") == uuid.UUID(repo_str)

    @pytest.mark.asyncio
    async def test_chat_llm_rate_limit_raises_retryable_503(self):
        pipeline, _, mock_llm = _make_pipeline()
        mock_llm.generate.side_effect = LLMRateLimitError("Rate limit exceeded")
        with pytest.raises(APIError) as exc_info:
            await pipeline.chat("question", uuid.uuid4(), [])
        assert exc_info.value.code == ErrorCode.SERVICE_UNAVAILABLE
        assert exc_info.value.retryable is True

    def test_clean_json_content_with_surrounding_prose(self):
        raw = (
            "Here is your answer:\n"
            "```json\n"
            '{"answer": "ok", "sources": [], "confidence": "high"}\n'
            "```\n"
            "Hope this helps!"
        )
        cleaned = RAGPipeline._clean_json_content(raw)
        data = json.loads(cleaned)
        assert data["answer"] == "ok"

    def test_clean_json_content_unclosed_fence(self):
        raw = '```json\n{"answer": "ok", "sources": [], "confidence": "high"}'
        cleaned = RAGPipeline._clean_json_content(raw)
        data = json.loads(cleaned)
        assert data["answer"] == "ok"

    def test_normalise_duck_typed_history(self):
        class CustomTurn:
            def __init__(self, role: str, content: str) -> None:
                self.role = role
                self.content = content

        items = [CustomTurn("user", "Hello from custom object")]
        normalised = RAGPipeline._normalise_history(items)
        assert len(normalised) == 1
        assert normalised[0].role == "user"
        assert normalised[0].content == "Hello from custom object"

    @pytest.mark.asyncio
    async def test_chat_custom_model_override(self):
        pipeline, _, mock_llm = _make_pipeline()
        await pipeline.chat("question", uuid.uuid4(), [], model="gpt-4o-mini")
        req_sent = mock_llm.generate.call_args.args[0]
        assert req_sent.model == "gpt-4o-mini"

    @pytest.mark.asyncio
    async def test_pipeline_async_lifecycle(self):
        mock_retriever = AsyncMock()
        mock_llm = AsyncMock()
        pipeline = RAGPipeline(retriever=mock_retriever, llm_gateway=mock_llm)

        async with pipeline as active_p:
            assert active_p is pipeline

        mock_llm.aclose.assert_awaited_once()
        mock_retriever.aclose.assert_awaited_once()




# ===========================================================================
# 35+: Fail-Closed Grounding in Normal Chat & Agentic Finalization
# ===========================================================================


class TestFailClosedPipelineFinalization:
    @staticmethod
    def _seed_grounded_db(repo_id: uuid.UUID, file_path: str = "src/auth/service.py", line_count: int = 100):
        from types import SimpleNamespace
        from unittest.mock import patch

        mock_db = MagicMock()

        def _get_file(db, repository_id, path):
            if repository_id == repo_id and path == file_path:
                return SimpleNamespace(line_count=line_count)
            return None

        return mock_db, patch("app.repositories.repository_files.get_file_by_path", side_effect=_get_file)

    @pytest.mark.asyncio
    async def test_normal_chat_empty_sources_fails_closed(self):
        repo_id = uuid.uuid4()
        mock_db, db_patch = self._seed_grounded_db(repo_id)
        chunk = _make_chunk(file_path="src/auth/service.py", start_line=10, end_line=20)
        llm_resp = _make_llm_response(
            answer="AuthService hashes tokens using HS256.",
            sources=[],
            confidence="high",
        )
        pipeline, _, _ = _make_pipeline(chunks=[chunk], llm_response=llm_resp)
        pipeline.grounding_validator = GroundingValidator(db_session=mock_db)

        with db_patch:
            result = await pipeline.chat("How does AuthService work?", repo_id, [])

        assert result.status == "no_match"
        assert result.confidence == "low"
        assert result.sources == []
        assert "HS256" not in result.answer

    @pytest.mark.asyncio
    async def test_normal_chat_out_of_span_citation_fails_closed(self):
        repo_id = uuid.uuid4()
        mock_db, db_patch = self._seed_grounded_db(repo_id, line_count=100)
        chunk = _make_chunk(file_path="src/auth/service.py", start_line=1, end_line=15)
        llm_resp = _make_llm_response(
            answer="Lines 40-50 implement token revocation.",
            sources=[{"file": "src/auth/service.py", "start_line": 40, "end_line": 50}],
            confidence="high",
        )
        pipeline, _, _ = _make_pipeline(chunks=[chunk], llm_response=llm_resp)
        pipeline.grounding_validator = GroundingValidator(db_session=mock_db)

        with db_patch:
            result = await pipeline.chat("How does token revocation work?", repo_id, [])

        assert result.status == "no_match"
        assert result.confidence == "low"
        assert result.sources == []
        assert "token revocation" not in result.answer

    @pytest.mark.asyncio
    async def test_normal_chat_cannot_spoof_non_completed_status_from_model_json(self):
        repo_id = uuid.uuid4()
        mock_db, db_patch = self._seed_grounded_db(repo_id)
        chunk = _make_chunk(file_path="src/auth/service.py", start_line=1, end_line=15)
        spoofed_resp = MagicMock(spec=LLMResponse)
        spoofed_resp.content = json.dumps(
            {
                "answer": "Ungrounded speculation disguised as no_match.",
                "sources": [],
                "confidence": "high",
                "status": "no_match",
            }
        )
        pipeline, _, _ = _make_pipeline(chunks=[chunk], llm_response=spoofed_resp)
        pipeline.grounding_validator = GroundingValidator(db_session=mock_db)

        with db_patch:
            result = await pipeline.chat("Explain auth", repo_id, [])

        assert result.status == "no_match"
        assert result.confidence == "low"
        assert result.sources == []
        assert "disguised" not in result.answer

    @pytest.mark.asyncio
    async def test_normal_chat_stream_fails_closed_on_unsupported_answer(self):
        repo_id = uuid.uuid4()
        mock_db, db_patch = self._seed_grounded_db(repo_id)
        chunk = _make_chunk(file_path="src/auth/service.py", start_line=1, end_line=15)
        llm_resp = _make_llm_response(
            answer="Speculative stream answer without valid evidence.",
            sources=[{"file": "src/auth/service.py", "start_line": 40, "end_line": 50}],
            confidence="high",
        )
        pipeline, _, _ = _make_pipeline(chunks=[chunk], llm_response=llm_resp)
        pipeline.grounding_validator = GroundingValidator(db_session=mock_db)

        events = []
        with db_patch:
            async for evt in pipeline.chat_stream("Explain auth", repo_id, []):
                events.append(evt)

        done_evt = next(e for e in events if e.get("event") == "done")
        done_ans = done_evt["answer"]
        assert done_ans.status == "no_match"
        assert done_ans.confidence == "low"
        assert done_ans.sources == []
        assert "Speculative stream answer" not in done_ans.answer

    @pytest.mark.asyncio
    async def test_finalize_agent_chat_accepts_tool_read_evidence_and_rejects_ungrounded(self):
        from ai.agent.schemas import AgentEvidenceItem

        repo_id = uuid.uuid4()
        mock_db, db_patch = self._seed_grounded_db(repo_id, file_path="src/auth/service.py", line_count=100)

        tool_ev = AgentEvidenceItem(
            repository_id=str(repo_id),
            source_type="file_read",
            file_path="src/auth/service.py",
            start_line=25,
            end_line=45,
            content="def verify_jwt(token):\n    return decode(token)\n",
            tool_name="read_file_range",
        )

        # 1. Citation inside tool-read span passes
        good_resp = _make_llm_response(
            answer="verify_jwt decodes the token.",
            sources=[{"file": "src/auth/service.py", "start_line": 25, "end_line": 40, "symbol": "verify_jwt"}],
            confidence="high",
        )
        pipeline, _, _ = _make_pipeline(llm_response=good_resp)
        pipeline.grounding_validator = GroundingValidator(db_session=mock_db)
        with db_patch:
            ok_ans = await pipeline.finalize_agent_chat(
                question="How does verify_jwt work?",
                repository_id=repo_id,
                evidence_chunks=[tool_ev],
                agent_metadata={"mode": "agentic", "tool_calls": 1},
            )
        assert ok_ans.status == "completed"
        assert ok_ans.confidence == "high"
        assert len(ok_ans.sources) == 1
        assert ok_ans.agent_metadata is not None
        assert ok_ans.agent_metadata["mode"] == "agentic"

        # 2. Citation outside tool-read span fails closed while preserving agent_metadata
        bad_resp = _make_llm_response(
            answer="Speculative claim about lines 70-80.",
            sources=[{"file": "src/auth/service.py", "start_line": 70, "end_line": 80}],
            confidence="high",
        )
        pipeline_bad, _, _ = _make_pipeline(llm_response=bad_resp)
        pipeline_bad.grounding_validator = GroundingValidator(db_session=mock_db)
        with db_patch:
            fail_ans = await pipeline_bad.finalize_agent_chat(
                question="How does verify_jwt work?",
                repository_id=repo_id,
                evidence_chunks=[tool_ev],
                agent_metadata={"mode": "agentic", "tool_calls": 1},
            )
        assert fail_ans.status == "no_match"
        assert fail_ans.confidence == "low"
        assert fail_ans.sources == []
        assert "Speculative claim" not in fail_ans.answer
        assert fail_ans.agent_metadata is not None
        assert fail_ans.agent_metadata["mode"] == "agentic"
        assert "context_metrics" in fail_ans.agent_metadata


class TestPromptBudgetEndToEndInvariants:
    """Section 2.5 tests for complete prompt assembly, tiny windows, streaming, repair, compression, and model limits."""

    @pytest.mark.asyncio
    async def test_mandatory_input_overflow_blocks_before_provider_call(self):
        from app.core.errors import APIError, ErrorCode

        chunks = [_make_chunk()]
        pipeline, _, mock_llm = _make_pipeline(chunks=chunks)
        pipeline.context_builder = ContextBuilder(max_context_tokens=900, reserved_output_tokens=200)
        pipeline._max_context_tokens = 900
        pipeline._max_output_tokens = 200

        with pytest.raises(APIError) as exc_info:
            await pipeline.chat(" ".join(f"word{i}" for i in range(600)), uuid.uuid4(), [])
        assert exc_info.value.code == ErrorCode.INVALID_REQUEST
        mock_llm.generate.assert_not_awaited()

        # System instruction override overflow also blocked before provider
        with pytest.raises(APIError) as exc_sys:
            await pipeline.chat(
                "Short question",
                uuid.uuid4(),
                [],
                system_instruction=" ".join(f"rule{i}" for i in range(600)),
            )
        assert exc_sys.value.code == ErrorCode.INVALID_REQUEST
        mock_llm.generate.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_tiny_window_keeps_output_reserve_and_rejects_nonpositive_capacity(self):
        from app.core.errors import APIError, ErrorCode

        pipeline, _, mock_llm = _make_pipeline(chunks=[_make_chunk()])
        pipeline.context_builder = ContextBuilder(max_context_tokens=512, reserved_output_tokens=512)
        pipeline._max_context_tokens = 512
        pipeline._max_output_tokens = 512

        with pytest.raises(APIError) as exc_info:
            await pipeline.chat("Where is auth?", uuid.uuid4(), [])
        assert exc_info.value.code == ErrorCode.INVALID_REQUEST
        mock_llm.generate.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_large_inventory_1000_files_fitted_and_exact_messages_dispatched(self):
        from types import SimpleNamespace

        from ai.context.models import RepositoryFile
        from ai.context.token_budget import estimate_request_tokens

        chunk = _make_chunk(file_path="src/auth/service.py", start_line=10, end_line=20)
        pipeline, _, mock_llm = _make_pipeline(chunks=[chunk])
        pipeline.context_builder = ContextBuilder(
            max_context_tokens=2200,
            provider="gemini",
            model="gemini-3.8-flash",
            reserved_output_tokens=200,
        )
        pipeline._max_context_tokens = 2200
        pipeline._max_output_tokens = 200

        repo_id = uuid.uuid4()
        files = [
            RepositoryFile(
                id=str(i),
                path=f"src/long/module/path/file_{i:04d}.py",
                language="python",
                size_bytes=500,
                line_count=50,
            )
            for i in range(1000)
        ]
        pipeline._get_repository_files = AsyncMock(return_value=files)

        mock_db = MagicMock()
        mock_db.execute.return_value.scalar_one_or_none.return_value = SimpleNamespace(line_count=100)
        pipeline.grounding_validator = GroundingValidator(db_session=mock_db)

        ans = await pipeline.chat("Where is authenticate defined?", repo_id, [])
        assert ans.status == "completed"
        dispatched_req = mock_llm.generate.call_args[0][0]
        assert dispatched_req.input_token_cap == 2000
        assert dispatched_req.max_tokens == 200
        actual_est = estimate_request_tokens(
            dispatched_req, provider=pipeline._provider, model=dispatched_req.model
        ).estimated_tokens
        assert actual_est <= dispatched_req.input_token_cap
        assert pipeline.last_metrics["final_prompt_estimated_tokens"] == actual_est
        assert pipeline.last_metrics["inventory_tokens"] >= 0

    @pytest.mark.asyncio
    async def test_stream_and_normal_send_equivalent_evidence_and_explicit_max_tokens(self):
        from types import SimpleNamespace

        from ai.llm.schemas import LLMResponseChunk

        chunk = _make_chunk(file_path="src/auth/service.py", start_line=10, end_line=20)
        answer_json = _make_llm_response().content

        class StreamLLM:
            def __init__(self):
                self.seen_stream_reqs = []
                self.generate = AsyncMock(return_value=LLMResponse(content=answer_json, model="gemini-3.8-flash"))

            async def generate_stream(self, req):
                self.seen_stream_reqs.append(req)
                yield LLMResponseChunk(delta=answer_json, index=0, finish_reason="stop")

        stream_llm = StreamLLM()
        pipeline = RAGPipeline(
            retriever=SimpleNamespace(retrieve=AsyncMock(return_value=[chunk])),
            llm_gateway=stream_llm,
            max_context_tokens=3000,
            max_output_tokens=333,
            model="gemini-3.8-flash",
        )
        events = [e async for e in pipeline.chat_stream("Where is auth?", uuid.uuid4(), [])]
        assert events[-1]["event"] == "done"
        assert len(stream_llm.seen_stream_reqs) == 1
        sent = stream_llm.seen_stream_reqs[0]
        assert sent.max_tokens == 333
        assert sent.input_token_cap == 3000 - 333
        assert pipeline.last_metrics["chunks_kept"] == 1

    @pytest.mark.asyncio
    async def test_repair_fits_bounded_output_or_fails_closed_without_dropping_evidence(self):
        from app.core.errors import APIError, ErrorCode

        chunk = _make_chunk(file_path="src/auth/service.py", start_line=10, end_line=20)
        pipeline, _, mock_llm = _make_pipeline(chunks=[chunk])
        # First response is huge malformed JSON; second is valid
        mock_llm.generate.side_effect = [
            LLMResponse(content="{ bad " + ("x" * 10_000), model="gemini-3.8-flash"),
            _make_llm_response(),
        ]
        # Give headroom large enough for base prompt + shrunk repair fragment
        base_prepared = await pipeline._prepare_chat("Where is auth?", uuid.uuid4(), [], None, None, None)
        assert not isinstance(base_prepared, RepositoryAnswer)
        # Normal repair succeeds and keeps frozen context message[1] intact
        res = await pipeline._generate_with_repair(
            messages=base_prepared.messages,
            original_question=base_prepared.question,
            request=base_prepared.request.model_copy(update={"input_token_cap": base_prepared.prompt_estimate.estimated_tokens + 200}),
        )
        assert res.status == "completed"
        second_req = mock_llm.generate.call_args_list[1][0][0]
        assert second_req.messages[1].content == base_prepared.messages[1].content

        # Tight cap leaves zero room even for minimum repair instruction -> stops at attempt 1 cleanly
        mock_llm.generate.reset_mock()
        mock_llm.generate.side_effect = [
            LLMResponse(content="{ malformed", model="gemini-3.8-flash"),
        ]
        tight_req = base_prepared.request.model_copy(update={"input_token_cap": base_prepared.prompt_estimate.estimated_tokens})
        with pytest.raises(APIError) as exc_tight:
            await pipeline._generate_with_repair(
                messages=base_prepared.messages,
                original_question=base_prepared.question,
                request=tight_req,
            )
        assert exc_tight.value.code == ErrorCode.INTERNAL_SERVER_ERROR
        assert mock_llm.generate.await_count == 1

    @pytest.mark.asyncio
    async def test_unconfigured_model_override_refused_before_dispatch(self):
        from app.core.errors import APIError, ErrorCode

        pipeline, _, mock_llm = _make_pipeline(chunks=[_make_chunk()])
        pipeline._model_context_limits = {"gemini:gemini-3.8-flash": 8192}

        with pytest.raises(APIError) as exc_info:
            await pipeline.chat("Where is auth?", uuid.uuid4(), [], model="unreviewed-model-x")
        assert exc_info.value.code == ErrorCode.SERVICE_UNAVAILABLE
        mock_llm.generate.assert_not_awaited()


class TestIndexConsistencyAndStreamingBuffering:
    @pytest.mark.asyncio
    async def test_stream_buffers_answer_until_final_state_check_and_rejects_overlap(self):
        from types import SimpleNamespace
        from ai.retrieval.index_state import RepositoryIndexState
        from app.core.errors import APIError, ErrorCode

        repo_id = uuid.uuid4()
        gen_holder = ["gen_1"]

        async def _flip_after_stream(_rid):
            return RepositoryIndexState(
                repository_id=repo_id,
                sync_status="SYNCED",
                active_index_generation=gen_holder[0],
                last_indexed_commit_sha="sha_1",
            )

        retriever = AsyncMock()
        chunk_1 = _make_chunk(
            file_path="src/auth.py",
            content="def verify_token():\n    return True",
            start_line=1,
            end_line=5,
        )
        chunk_1.repository_id = repo_id
        chunk_1.metadata = {"index_generation": "gen_1"}
        retriever.retrieve.return_value = [chunk_1]

        stream_called = False

        class _FlippingStreamLLM:
            async def generate_stream(self, _req):
                nonlocal stream_called
                stream_called = True
                yield SimpleNamespace(delta='{"answer": "Token stays secret stale prose', model="gemini-3.8-flash")
                yield SimpleNamespace(delta='.", "sources": [{"file": "src/auth.py", "start_line": 1, "end_line": 5}], "confidence": "high"}', model="gemini-3.8-flash")
                gen_holder[0] = "gen_2"

        mock_gv = AsyncMock(spec=GroundingValidator)
        mock_gv.validate_sources.side_effect = lambda ans, *_a, **_kw: ans

        pipeline = RAGPipeline(
            retriever=retriever,
            llm_gateway=_FlippingStreamLLM(),
            grounding_validator=mock_gv,
            state_reader=_flip_after_stream,
            require_ready_index=True,
        )
        emitted: list[dict[str, Any]] = []
        with pytest.raises(APIError) as err:
            async for ev in pipeline.chat_stream("How does auth work?", repo_id, []):
                emitted.append(ev)

        assert stream_called is True
        assert err.value.code == ErrorCode.SERVICE_UNAVAILABLE
        assert err.value.retryable is True
        # Status events stay live, but ZERO answer prose or done event leaked before final state pass!
        assert [e.get("event") for e in emitted if e.get("event") == "answer"] == []
        assert [e.get("event") for e in emitted if e.get("event") == "done"] == []
        assert any(e.get("event") == "status" for e in emitted)

    @pytest.mark.asyncio
    async def test_stream_emits_answer_and_done_when_final_state_is_consistent(self):
        from types import SimpleNamespace
        from ai.retrieval.index_state import RepositoryIndexState

        repo_id = uuid.uuid4()

        async def _steady_state(_rid):
            return RepositoryIndexState(
                repository_id=repo_id,
                sync_status="SYNCED",
                active_index_generation="gen_steady",
                last_indexed_commit_sha="sha_steady",
            )

        retriever = AsyncMock()
        chunk_steady = _make_chunk(
            file_path="src/auth.py",
            content="def verify_token():\n    return True",
            start_line=1,
            end_line=5,
        )
        chunk_steady.repository_id = repo_id
        chunk_steady.metadata = {"index_generation": "gen_steady"}
        retriever.retrieve.return_value = [chunk_steady]

        class _SteadyStreamLLM:
            async def generate_stream(self, _req):
                yield SimpleNamespace(delta='{"answer": "Auth uses verify_token.", "sources": [{"file": "src/auth.py", "start_line": 1, "end_line": 5}], "confidence": "high"}', model="gemini-3.8-flash")

        mock_gv = AsyncMock(spec=GroundingValidator)
        mock_gv.validate_sources.side_effect = lambda ans, *_a, **_kw: ans

        pipeline = RAGPipeline(
            retriever=retriever,
            llm_gateway=_SteadyStreamLLM(),
            grounding_validator=mock_gv,
            state_reader=_steady_state,
            require_ready_index=True,
        )
        emitted = [ev async for ev in pipeline.chat_stream("How does auth work?", repo_id, [])]
        kinds = [ev["event"] for ev in emitted]
        assert "answer" in kinds
        assert kinds[-1] == "done"
        assert emitted[-1]["answer"].status == "completed"
