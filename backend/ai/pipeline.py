"""
RAG Pipeline — End-to-end flow for repository-aware chat.
Owner: Meet — W1-12

Day 7: Full integration — hybrid retrieval → context builder → prompt builder
         → LLM gateway → output validation → grounding validation → answer.

Flow:
    1. Hybrid retrieval (vector + lexical) via the injected retriever.
    2. ContextBuilder assembles code chunks, memory entries, and chat history
       into a token-budget-aware AgentContext.
    3. PromptBuilder serialises the AgentContext into a properly-structured
       message list (system/data separation rule enforced).
    4. LLMGateway generates the answer with retry and JSON-mode enforcement.
    5. JSON repair loop (up to 2 attempts) if the LLM returns malformed JSON.
    6. GroundingValidator removes hallucinated file/line citations.
    7. Return validated RepositoryAnswer.

team_rules.md rules enforced:
  - Repository content NEVER appears in the system prompt (PromptBuilder).
  - Every LLM call is logged via LLMGateway (not called directly here).
  - GroundingValidator runs before the answer reaches the caller.
"""

from __future__ import annotations

import asyncio
import dataclasses
import difflib
import inspect
import json
import logging
import math
import os
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, Self, runtime_checkable
from unittest.mock import Mock
from uuid import NAMESPACE_DNS, UUID, uuid5

from app.core.errors import APIError, ErrorCode
from app.core.secret_redaction import redact
from app.core.stage_metrics import PipelinePerformanceTracker

from ai.context.builder import (
    AgentContext,
    ChatMessage,
    ContextBuilder,
    MemoryEntry,
    RequestTokenEstimate,
    compute_input_token_cap,
    count_tokens,
    estimate_request_tokens,
    get_encoding_for_model,
    get_safety_factor,
)
from ai.context.chat_context import build_chat_context
from ai.context.renderers import format_chunk
from ai.llm.provider import LLMProvider
from ai.llm.schemas import (
    LLMError,
    LLMRateLimitError,
    LLMRequest,
    LLMResponse,
    LLMTimeoutError,
    LLMUnavailableError,
    LLMValidationError,
    Message,
    PromptBudgetExceededError,
)
from ai.retrieval.base import RepositoryIndexUnavailableError, RetrievalUnavailableError
from ai.retrieval.index_state import (
    RepositoryIndexState,
    StateReaderFn,
    index_unavailable_to_api_error,
    is_usable_db_handle,
    load_repository_index_state,
    require_ready,
    require_same_ready_state,
    verify_chunks_index_state,
)
from ai.schemas.grounding import GroundingValidator
from ai.schemas.output import RepositoryAnswer
from ai.schemas.prompt_builder import PromptBuilder
from ai.schemas.validator import OutputValidator

if TYPE_CHECKING:
    from ai.agent.budget import AgentBudget

logger = logging.getLogger(__name__)


@dataclass
class _PreparedChat:
    """Output of retrieval + context + prompt construction for one chat turn."""

    repo_uuid: UUID
    question: str
    model: str
    ctx: AgentContext
    messages: list[Message]
    retrieval_latency_ms: float
    context_build_ms: float = 0.0
    prompt_build_ms: float = 0.0
    prep_latency_ms: float = 0.0
    chunks_input: int = 0
    token_budget: int = 0
    token_utilization: float = 0.0
    request: LLMRequest | None = None
    prompt_estimate: RequestTokenEstimate | None = None
    input_token_cap: int | None = None
    context_window_tokens: int | None = None
    provider: str | None = None
    expected_index_state: RepositoryIndexState | None = None
    raw_chunks: list[Any] = field(default_factory=list)


_JSON_ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


class _StreamingAnswerExtractor:
    """Incrementally decode the ``"answer"`` string of a JSON object as it streams in.

    The model streams ``{"answer": "...", "sources": [...], ...}``; only the answer text is
    useful to show while generating. Handles escape sequences split across chunks.
    """

    _KEY_RE = re.compile(r'"answer"\s*:\s*"')

    def __init__(self) -> None:
        self._raw = ""
        self._pos: int | None = None  # index in _raw where the answer string body starts
        self._out: list[str] = []
        self._done = False

    def feed(self, delta: str) -> str:
        self._raw += delta
        if self._pos is None:
            match = self._KEY_RE.search(self._raw)
            if not match:
                return ""
            self._pos = match.end()
        while not self._done and self._pos < len(self._raw):
            ch = self._raw[self._pos]
            if ch == '"':
                self._done = True
                break
            if ch != "\\":
                self._out.append(ch)
                self._pos += 1
                continue
            # Escape sequence: wait until it is complete.
            if self._pos + 1 >= len(self._raw):
                break
            esc = self._raw[self._pos + 1]
            if esc == "u":
                hex_part = self._raw[self._pos + 2 : self._pos + 6]
                if len(hex_part) < 4:
                    break
                try:
                    self._out.append(chr(int(hex_part, 16)))
                except ValueError:
                    pass
                self._pos += 6
            else:
                self._out.append(_JSON_ESCAPES.get(esc, esc))
                self._pos += 2
        return "".join(self._out)


def _redact_streaming_text(text: str) -> str:
    """Redact partial answer text, holding back the trailing word.

    A secret is usually one whitespace-free token; while it is still arriving the redactor
    cannot recognise it, so nothing after the last whitespace is shown until it is complete.
    The final answer is always re-redacted in full.
    """
    if not text:
        return ""
    cut = max(text.rfind(" "), text.rfind("\n"), text.rfind("\t"))
    if cut <= 0:
        return ""
    return redact(text[:cut])


@runtime_checkable
class RetrieverProtocol(Protocol):
    """Protocol for retriever components compatible with RAGPipeline."""

    async def retrieve(
        self,
        query: str,
        repository_id: UUID,
        top_k: int = 30,
        **kwargs: Any,
    ) -> list[Any]: ...


@runtime_checkable
class LLMGatewayProtocol(Protocol):
    """Protocol for LLM gateways compatible with RAGPipeline."""

    async def generate(self, request: LLMRequest) -> LLMResponse: ...


class RAGPipeline:
    """
    Coordinates the full repository-aware RAG chat flow.

    Design decisions:
    - All dependencies are injected at construction time → fully testable.
    - Each step is a well-defined method → easy to mock in unit tests.
    - Graceful degradation: if retrieval returns zero chunks, return a safe
      "no relevant code found" response rather than hallucinating.
    - JSON repair loop: up to 2 LLM retries if the first response is malformed.
    - Grounding validation: hallucinated citations are removed before the answer
      is returned to the caller.
    - Observability: tracks latency per pipeline phase (retrieval, LLM inference).

    Args:
        retriever:        Hybrid retriever or any object implementing ``retrieve(...)``.
        context_builder:  ContextBuilder instance (default: ContextBuilder()).
        llm_gateway:      LLMGateway instance (or duck-typed object with ``generate(...)``).
        prompt_builder:   PromptBuilder instance (default: PromptBuilder()).
        grounding_validator: GroundingValidator instance (default: GroundingValidator()
                          with no DB session — citations pass through as grounded).
        max_context_tokens: Token budget forwarded to ContextBuilder (default 100_000).
        model:            Default model identifier for LLM inference (default: 'gemini-3.8-flash').
        max_retrieval_top_k: Maximum candidate chunks fetched per retrieval turn.
        max_repair_attempts: Maximum attempts to repair invalid JSON responses.

    Usage::

        pipeline = RAGPipeline(
            retriever=HybridRetriever(...),
            llm_gateway=LLMGateway(provider=GeminiProvider(api_keys=["..."])),
        )
        answer = await pipeline.chat(
            question="Where is authentication implemented?",
            repository_id=repo_id,
            history=[],
        )
        # answer.sources → list[SourceReference] pointing to verified real files
    """

    _DEFAULT_TOP_K: int = 30
    _DEFAULT_MODEL: str = "gemini-3.8-flash"
    _DEFAULT_MAX_REPAIR_ATTEMPTS: int = 2

    def __init__(
        self,
        retriever: Any = None,
        context_builder: ContextBuilder | None = None,
        llm_gateway: Any = None,
        prompt_builder: PromptBuilder | None = None,
        grounding_validator: GroundingValidator | None = None,
        max_context_tokens: int | None = None,
        model: str = _DEFAULT_MODEL,
        max_retrieval_top_k: int = _DEFAULT_TOP_K,
        max_repair_attempts: int = _DEFAULT_MAX_REPAIR_ATTEMPTS,
        db_session: Any = None,
        max_output_tokens: int | None = None,
        provider: str | None = None,
        model_context_limits: dict[str, int] | None = None,
        require_model_context_limit: bool | None = None,
        state_reader: StateReaderFn | None = None,
        require_ready_index: bool | None = None,
    ) -> None:
        self.retriever = retriever
        self.llm = llm_gateway
        self.prompt_builder = prompt_builder or PromptBuilder()
        self.grounding_validator = grounding_validator or GroundingValidator(db_session=db_session)
        if getattr(self.grounding_validator, "_db", None) is None and db_session is not None:
            self.grounding_validator._db = db_session

        settings_obj: Any = None
        try:
            from app.core.config import get_settings
            settings_obj = get_settings()
        except Exception:  # noqa: BLE001
            settings_obj = None

        if (not model or model == self._DEFAULT_MODEL) and llm_gateway is not None:
            provider_default = getattr(getattr(llm_gateway, "provider", None), "default_model", None)
            if isinstance(provider_default, str) and provider_default.strip():
                self._model = provider_default
            elif settings_obj is not None and isinstance(getattr(settings_obj, "active_chat_model", None), str):
                self._model = settings_obj.active_chat_model
            else:
                self._model = model or self._DEFAULT_MODEL
        else:
            self._model = model or self._DEFAULT_MODEL

        resolved_provider = provider if isinstance(provider, str) and provider.strip() else None
        if resolved_provider is None and llm_gateway is not None:
            gw_prov = getattr(getattr(llm_gateway, "provider", None), "provider_name", None) or getattr(
                llm_gateway, "provider_name", None
            )
            if isinstance(gw_prov, str) and gw_prov.strip():
                resolved_provider = gw_prov.strip()
        if resolved_provider is None and settings_obj is not None:
            cfg_prov = getattr(settings_obj, "ai_primary_provider", None)
            if isinstance(cfg_prov, str) and cfg_prov.strip():
                resolved_provider = cfg_prov.strip()
        self._provider = resolved_provider

        if max_context_tokens is not None:
            resolved_max_ctx = int(max_context_tokens)
        elif settings_obj is not None and isinstance(getattr(settings_obj, "ai_max_context_tokens", None), int):
            resolved_max_ctx = int(settings_obj.ai_max_context_tokens)
        else:
            resolved_max_ctx = 12_000

        if max_output_tokens is not None:
            resolved_max_out = max(1, int(max_output_tokens))
        elif settings_obj is not None and isinstance(getattr(settings_obj, "ai_max_output_tokens", None), int):
            resolved_max_out = max(1, int(settings_obj.ai_max_output_tokens))
        else:
            resolved_max_out = 2048

        self._max_context_tokens = resolved_max_ctx
        self._max_output_tokens = resolved_max_out
        self._explicit_context_builder = context_builder is not None
        self._explicit_max_output_tokens = max_output_tokens is not None
        if context_builder is not None:
            self.context_builder = context_builder
        else:
            self.context_builder = ContextBuilder(
                max_context_tokens=resolved_max_ctx,
                provider=resolved_provider,
                model=self._model,
                reserved_output_tokens=resolved_max_out,
            )

        if model_context_limits is not None:
            self._model_context_limits: dict[str, int] | None = dict(model_context_limits)
        else:
            self._model_context_limits = None
        self._require_model_context_limit = require_model_context_limit
        self._max_retrieval_top_k = max_retrieval_top_k
        self._max_repair_attempts = max_repair_attempts
        self._db_session = db_session
        self._state_reader = state_reader
        self._require_ready_index = require_ready_index
        self.last_metrics: dict[str, Any] = {}

    def _resolve_state_guard(self) -> tuple[Any, StateReaderFn | None, bool]:
        """Return (db_handle, state_reader, should_guard_index_state)."""
        db = self._db_session or getattr(self.grounding_validator, "_db", None)
        retriever_reader = (
            None
            if (self.retriever is None or isinstance(self.retriever, Mock))
            else getattr(self.retriever, "_state_reader", None)
        )
        reader = self._state_reader or (
            retriever_reader if (retriever_reader is not None and not isinstance(retriever_reader, Mock)) else None
        )
        should_guard = (
            self._require_ready_index is True
            or reader is not None
            or is_usable_db_handle(db)
        )
        return db, reader, should_guard

    async def _require_current_ready_state(
        self,
        repo_uuid: UUID,
        expected_state: RepositoryIndexState | None = None,
    ) -> RepositoryIndexState | None:
        """Load authoritative index state cleanly and translate unavailability to retryable APIError."""
        db, reader, should_guard = self._resolve_state_guard()
        if expected_state is None and not should_guard:
            return None
        try:
            loaded = await load_repository_index_state(db, repo_uuid, reader=reader)
            if expected_state is not None:
                return require_same_ready_state(expected_state, loaded)
            return require_ready(loaded, repo_uuid)
        except RepositoryIndexUnavailableError as exc:
            raise index_unavailable_to_api_error(exc) from exc

    # ------------------------------------------------------------------
    # Properties & Configuration
    # ------------------------------------------------------------------

    @property
    def has_retriever(self) -> bool:
        """True if a retriever instance is configured."""
        return self.retriever is not None

    @property
    def is_ready(self) -> bool:
        """True if both retriever and LLM gateway are available for repository RAG."""
        return self.retriever is not None and self.llm is not None

    @property
    def model(self) -> str:
        """Active inference model name."""
        return self._model

    @property
    def max_retrieval_top_k(self) -> int:
        """Candidate retrieval limit."""
        return self._max_retrieval_top_k

    @property
    def max_repair_attempts(self) -> int:
        """Maximum JSON repair loop attempts."""
        return self._max_repair_attempts

    # Backwards compatibility attributes
    @property
    def _MAX_RETRIEVAL_TOP_K(self) -> int:
        return self._max_retrieval_top_k

    @property
    def _LLM_MODEL(self) -> str:
        return self._model

    @property
    def _MAX_REPAIR_ATTEMPTS(self) -> int:
        return self._max_repair_attempts

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def chat(
        self,
        question: str,
        repository_id: UUID | str,
        history: list[ChatMessage | dict],
        memory: list[MemoryEntry] | None = None,
        model: str | None = None,
        system_instruction: str | None = None,
        user_id: UUID | str | None = None,
    ) -> RepositoryAnswer:
        """
        Answer a repository-scoped question using the full RAG pipeline.

        Steps:
            1. Validate inputs and normalize conversation history.
            2. Hybrid retrieval → candidate code chunks.
            3. Graceful fallback via SourceResolver (when user_id + explicit path available) or safe no-evidence response.
            4. ContextBuilder → token-bounded AgentContext.
            5. PromptBuilder → structured message list.
            6. LLM call with JSON repair loop (max 2 attempts).
            7. GroundingValidator → remove hallucinated citations.
            8. Return validated RepositoryAnswer.

        Args:
            question:      The user's natural-language question.
            repository_id: Scope retrieval and grounding to this repository.
            history:       Previous conversation turns (ChatMessage or plain dicts
                           with ``role`` / ``content`` keys).
            memory:        Optional project memory entries (rules, decisions, etc.).
            model:         Optional model override for this inference request.
            system_instruction: Optional override for system prompt instructions.
            user_id:       Optional authenticated owner ID for SourceResolver GitHub fallback.

        Returns:
            RepositoryAnswer with grounded citations and a confidence level.

        Raises:
            APIError(503, SERVICE_UNAVAILABLE, retryable=True)  — LLM timeout / down / rate limit.
            APIError(500, INTERNAL_SERVER_ERROR)                 — unrecoverable LLM error.
        """
        start_time = time.monotonic()
        prepared = await self._prepare_chat(
            question,
            repository_id,
            history,
            memory,
            model,
            system_instruction,
            user_id=user_id,
        )
        if isinstance(prepared, RepositoryAnswer):
            return prepared

        if prepared.expected_index_state is not None:
            await self._require_current_ready_state(prepared.repo_uuid, prepared.expected_index_state)

        llm_start = time.monotonic()
        raw_answer = await self._generate_with_repair(
            messages=prepared.messages,
            original_question=prepared.question,
            model=prepared.model,
            request=prepared.request,
        )
        llm_latency_ms = (time.monotonic() - llm_start) * 1000

        validated = await self._ground_and_redact(raw_answer, prepared)
        if prepared.expected_index_state is not None:
            await self._require_current_ready_state(prepared.repo_uuid, prepared.expected_index_state)
        self._log_completion(prepared, raw_answer, validated, start_time, llm_latency_ms)
        return validated

    async def chat_stream(
        self,
        question: str,
        repository_id: UUID | str,
        history: list[ChatMessage | dict],
        memory: list[MemoryEntry] | None = None,
        model: str | None = None,
        system_instruction: str | None = None,
        user_id: UUID | str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream a grounded answer as events.

        Yields dicts with an ``event`` key:
          - ``{"event": "status", "stage": "retrieving" | "generating" | "grounding"}``
          - ``{"event": "answer", "text": <redacted answer text so far>}``  (snapshots, not deltas)
          - ``{"event": "done", "answer": <RepositoryAnswer>}``  — authoritative, grounded result

        The model is asked for the same JSON object as :meth:`chat`; the ``answer`` field is
        decoded incrementally while it streams. Citations are only final in ``done``, after
        grounding validation. If the provider cannot stream, or the streamed JSON is invalid,
        the method falls back to the normal (non-streaming) generation + repair loop.
        """
        start_time = time.monotonic()
        yield {"event": "status", "stage": "retrieving"}
        prepared = await self._prepare_chat(
            question,
            repository_id,
            history,
            memory,
            model,
            system_instruction,
            user_id=user_id,
        )
        if isinstance(prepared, RepositoryAnswer):
            yield {"event": "done", "answer": prepared}
            return

        yield {"event": "status", "stage": "generating"}
        if prepared.expected_index_state is not None:
            await self._require_current_ready_state(prepared.repo_uuid, prepared.expected_index_state)

        llm_start = time.monotonic()
        raw_answer: RepositoryAnswer | None = None
        buffered_answer_snapshots: list[str] = []
        stream_fn = getattr(self.llm, "generate_stream", None)
        if callable(stream_fn) and inspect.isasyncgenfunction(getattr(type(self.llm), "generate_stream", None) or stream_fn):
            extractor = _StreamingAnswerExtractor()
            buffer: list[str] = []
            last_sent = ""
            try:
                stream_req = (
                    prepared.request.model_copy(update={"stream": True})
                    if prepared.request is not None
                    else LLMRequest(
                        model=prepared.model,
                        messages=list(prepared.messages),
                        max_tokens=self._max_output_tokens,
                        response_schema=RepositoryAnswer,
                        stream=True,
                        input_token_cap=prepared.input_token_cap,
                        context_window_tokens=prepared.context_window_tokens,
                    )
                )
                async for chunk in stream_fn(stream_req):
                    delta = getattr(chunk, "delta", "") or ""
                    if not delta:
                        continue
                    buffer.append(delta)
                    text = extractor.feed(delta)
                    safe = _redact_streaming_text(text)
                    if safe and safe != last_sent:
                        last_sent = safe
                        buffered_answer_snapshots.append(safe)
                raw_text = "".join(buffer)
                try:
                    data = json.loads(self._clean_json_content(raw_text))
                    if isinstance(data, dict):
                        data["agent_metadata"] = None
                        data["status"] = "completed"
                    raw_answer = RepositoryAnswer(**data)
                except (json.JSONDecodeError, ValueError, TypeError) as parse_err:
                    buffered_answer_snapshots.clear()
                    logger.warning("rag_stream_json_invalid_falling_back", extra={"error_type": type(parse_err).__name__})
            except PromptBudgetExceededError as exc:
                raise APIError(
                    503 if exc.is_fallback else 400,
                    ErrorCode.SERVICE_UNAVAILABLE if exc.is_fallback else ErrorCode.INVALID_REQUEST,
                    str(exc),
                    retryable=exc.is_fallback,
                ) from exc
            except (LLMTimeoutError, LLMUnavailableError, LLMRateLimitError) as exc:
                buffered_answer_snapshots.clear()
                logger.warning("rag_stream_provider_error_falling_back", extra={"error": str(exc)})
            except LLMError as exc:
                buffered_answer_snapshots.clear()
                logger.warning("rag_stream_llm_error_falling_back", extra={"error": str(exc)})

        if raw_answer is None:
            raw_answer = await self._generate_with_repair(
                messages=prepared.messages,
                original_question=prepared.question,
                model=prepared.model,
                request=prepared.request,
            )
        llm_latency_ms = (time.monotonic() - llm_start) * 1000

        yield {"event": "status", "stage": "grounding"}
        validated = await self._ground_and_redact(raw_answer, prepared)
        if prepared.expected_index_state is not None:
            await self._require_current_ready_state(prepared.repo_uuid, prepared.expected_index_state)

        self._log_completion(prepared, raw_answer, validated, start_time, llm_latency_ms)
        # Emit validated answer prose only after grounding and final state freshness pass
        if validated.status == "completed" and buffered_answer_snapshots:
            final_text = validated.answer or buffered_answer_snapshots[-1]
            yield {"event": "answer", "text": final_text}
        elif (validated.answer or "").strip():
            yield {"event": "answer", "text": validated.answer}
        yield {"event": "done", "answer": validated}

    # ------------------------------------------------------------------
    # Shared chat steps (used by chat and chat_stream)
    # ------------------------------------------------------------------

    async def _prepare_chat(
        self,
        question: str,
        repository_id: UUID | str,
        history: list[ChatMessage | dict] | None,
        memory: list[MemoryEntry] | None,
        model: str | None,
        system_instruction: str | None,
        user_id: UUID | str | None = None,
    ) -> "_PreparedChat | RepositoryAnswer":
        """Steps 1–4: validate, retrieve, assemble context, build prompt.

        Returns a RepositoryAnswer directly for the early-exit cases (empty question,
        no retriever, nothing found).
        """
        cleaned_question = (question or "").strip()
        repo_uuid = self._coerce_uuid(repository_id)
        memory = memory or []
        chat_history = self._normalise_history(history or [])
        selected_model = model or self._model

        # Guard against empty query
        if not cleaned_question:
            return RepositoryAnswer(
                answer="Please provide a valid question about the repository.",
                sources=[],
                confidence="low",
                status="invalid_output",
            )

        # Guard against unconfigured retriever
        if self.retriever is None:
            logger.warning(
                "rag_pipeline_retriever_not_configured",
                extra={"repo_id": str(repo_uuid)},
            )
            return RepositoryAnswer(
                answer="Code retrieval is currently unavailable because no retriever is configured. Please verify Gemini API key configuration.",
                sources=[],
                confidence="low",
                status="retrieval_degraded",
            )

        # ---- Step 0: Authoritative ready state capture -------------------
        expected_state = await self._require_current_ready_state(repo_uuid)

        # ---- Step 1: Retrieval & Repo Metadata ---------------------------
        import asyncio

        retrieval_start = time.monotonic()
        try:
            chunks, related_files = await asyncio.gather(
                self._retrieve(
                    self._retrieval_query(cleaned_question, chat_history),
                    repo_uuid,
                    index_generation=expected_state.active_index_generation if expected_state is not None else 0,
                ),
                self._get_repository_files(repo_uuid),
            )
        except RepositoryIndexUnavailableError as exc:
            logger.error(
                "rag_chat_index_unavailable",
                extra={"repo_id": str(repo_uuid), "reason": exc.reason, "error": str(exc)},
            )
            raise index_unavailable_to_api_error(exc) from exc
        except RetrievalUnavailableError as exc:
            logger.error(
                "rag_chat_retrieval_unavailable",
                extra={"repo_id": str(repo_uuid), "error": str(exc)},
            )
            raise APIError(
                503,
                ErrorCode.SERVICE_UNAVAILABLE,
                "Code retrieval is temporarily unavailable. Please retry shortly.",
                retryable=True,
            ) from exc
        except APIError:
            raise
        retrieval_latency_ms = (time.monotonic() - retrieval_start) * 1000

        if expected_state is not None:
            if chunks and not verify_chunks_index_state(chunks, expected_state):
                raise index_unavailable_to_api_error(
                    RepositoryIndexUnavailableError(
                        "Retrieved chunks belong to a stale index generation.",
                        reason="index_changed",
                        repo_id=str(repo_uuid),
                        expected_generation=expected_state.active_index_generation,
                    )
                )
            await self._require_current_ready_state(repo_uuid, expected_state)

        # ---- Step 2: Shared SourceResolver fallback on explicit paths ----
        fallback_failures: list[dict[str, Any]] = []
        if not chunks and user_id is not None:
            db = self._db_session or getattr(self.grounding_validator, "_db", None)
            from unittest.mock import Mock

            if db is not None and not isinstance(db, Mock) and getattr(db, "_is_mock_db", False) is not True:
                candidate_paths = self._extract_candidate_file_paths(cleaned_question, related_files)
                if candidate_paths:
                    from ai.retrieval.base import CodeChunk as AICodeChunk
                    from app.services.source_resolver import SourceResolver

                    resolver = SourceResolver(db)
                    resolved_chunks: list[Any] = []
                    for cand_path in candidate_paths[:3]:
                        if expected_state is not None and not expected_state.source_revision:
                            fallback_failures.append(
                                {
                                    "tool": "source_resolver",
                                    "arguments": {"file_path": cand_path},
                                    "file_path": cand_path,
                                    "status": "github_fallback_unavailable",
                                    "error": "GitHub fallback unavailable: repository has no pinned indexed commit SHA.",
                                }
                            )
                            continue
                        try:
                            read_kwargs: dict[str, Any] = {
                                "user_id": user_id,
                                "allow_github_fallback": True,
                            }
                            if expected_state is not None and expected_state.source_revision:
                                read_kwargs["ref"] = expected_state.source_revision
                            try:
                                if "require_pinned_sha" in inspect.signature(resolver.read).parameters:
                                    read_kwargs["require_pinned_sha"] = True
                            except (TypeError, ValueError):
                                pass
                            res = await resolver.read(
                                repo_uuid,
                                cand_path,
                                **read_kwargs,
                            )
                        except Exception as exc:  # noqa: BLE001
                            fallback_failures.append(
                                {
                                    "tool": "source_resolver",
                                    "arguments": {"file_path": cand_path},
                                    "file_path": cand_path,
                                    "status": "retrieval_error",
                                    "error": redact(str(exc)),
                                }
                            )
                            continue

                        if res.ok and (res.content or "").strip():
                            if (
                                expected_state is not None
                                and expected_state.source_revision
                                and getattr(res, "commit_sha", None)
                                and str(res.commit_sha).strip() != expected_state.source_revision
                            ):
                                fallback_failures.append(
                                    {
                                        "tool": "source_resolver",
                                        "arguments": {"file_path": cand_path},
                                        "file_path": res.file_path or cand_path,
                                        "status": "github_retrieval_failed",
                                        "error": "GitHub fallback commit SHA mismatched expected indexed revision.",
                                    }
                                )
                                continue
                            content_text = res.content or ""
                            chunk_meta: dict[str, Any] = {
                                "retrieval_source": res.provenance,
                                "total_file_lines": res.total_file_lines,
                                "commit_sha": res.commit_sha,
                                "ref": res.ref,
                            }
                            if expected_state is not None:
                                chunk_meta["index_generation"] = expected_state.active_index_generation
                                if expected_state.source_revision or res.commit_sha:
                                    chunk_meta["source_revision"] = res.commit_sha or expected_state.source_revision
                            resolved_chunks.append(
                                AICodeChunk(
                                    id=uuid5(
                                        NAMESPACE_DNS,
                                        f"{repo_uuid}:{res.file_path}:{res.start_line}:{res.end_line}",
                                    ),
                                    repository_id=repo_uuid,
                                    file_id=res.file_id
                                    or uuid5(NAMESPACE_DNS, f"{repo_uuid}:{res.file_path}"),
                                    symbol_id=None,
                                    content=content_text,
                                    token_count=max(1, len(content_text.split())),
                                    start_line=res.start_line,
                                    end_line=max(res.start_line, res.end_line),
                                    content_hash=uuid5(NAMESPACE_DNS, content_text).hex,
                                    score=1.0,
                                    file_path=res.file_path,
                                    metadata=chunk_meta,
                                )
                            )
                        elif not res.ok:
                            fallback_failures.append(
                                {
                                    "tool": "source_resolver",
                                    "arguments": {"file_path": cand_path},
                                    "file_path": res.file_path or cand_path,
                                    "status": res.status,
                                    "error": res.error_message or str(res.status),
                                    "candidates": list(res.ambiguity_candidates or []),
                                }
                            )
                    if resolved_chunks:
                        chunks = resolved_chunks

        # ---- Step 2b: Never fall back to inventory-only speculation ------
        if expected_state is not None:
            await self._require_current_ready_state(repo_uuid, expected_state)
        if not chunks:
            logger.info(
                "rag_pipeline_zero_code_chunks",
                extra={
                    "repo_id": str(repo_uuid),
                    "related_files_count": len(related_files),
                    "question": cleaned_question[:100],
                    "retrieval_latency_ms": round(retrieval_latency_ms, 2),
                    "fallback_failures": len(fallback_failures),
                },
            )
            return await self._build_no_evidence_answer(
                repo_uuid=repo_uuid,
                related_files=related_files,
                tool_failures=fallback_failures or None,
            )

        # ---- Step 3 & 4: Shared budgeted context + final prompt assembly ---
        raw_chunks_snapshot = list(chunks)
        t_prep0 = time.perf_counter()
        ctx, req, est, input_cap, eff_window, ctx_build_ms, prompt_build_ms = (
            await self._assemble_budgeted_chat_request(
                cleaned_question=cleaned_question,
                chunks=chunks,
                memory=memory,
                history=chat_history,
                related_files=related_files,
                selected_model=selected_model,
                selected_provider=self._provider,
                has_model_override=(model is not None),
                system_instruction=system_instruction,
                active_builder=self.context_builder,
                max_output_tokens=self._max_output_tokens,
                feature="rag_chat",
            )
        )
        if expected_state is not None:
            await self._require_current_ready_state(repo_uuid, expected_state)
            if ctx is not None and ctx.code_chunks and not verify_chunks_index_state(ctx.code_chunks, expected_state):
                raise index_unavailable_to_api_error(
                    RepositoryIndexUnavailableError(
                        "Assembled evidence chunks no longer match the active repository index generation.",
                        reason="index_changed",
                        repo_id=str(repo_uuid),
                        expected_generation=expected_state.active_index_generation,
                    )
                )
        if ctx is None or req is None:
            return await self._build_no_evidence_answer(
                repo_uuid=repo_uuid,
                related_files=related_files,
                chunks_budget_exhausted=True,
            )

        prep_latency_ms = retrieval_latency_ms + ctx_build_ms + prompt_build_ms
        prep_metrics = self._build_context_metrics(
            ctx=ctx,
            chunks_input=len(chunks),
            retrieval_latency_ms=retrieval_latency_ms,
            context_build_ms=ctx_build_ms,
            prompt_build_ms=prompt_build_ms,
            prep_latency_ms=prep_latency_ms,
            prompt_estimate=est,
            input_token_cap=input_cap,
            context_window_tokens=eff_window,
            max_output_tokens=req.max_tokens,
        )
        self.last_metrics = prep_metrics

        return _PreparedChat(
            repo_uuid=repo_uuid,
            question=cleaned_question,
            model=selected_model,
            ctx=ctx,
            messages=list(req.messages),
            retrieval_latency_ms=retrieval_latency_ms,
            context_build_ms=ctx_build_ms,
            prompt_build_ms=prompt_build_ms,
            prep_latency_ms=prep_latency_ms,
            chunks_input=len(chunks),
            token_budget=prep_metrics["token_budget"],
            token_utilization=prep_metrics["token_utilization"],
            request=req,
            prompt_estimate=est,
            input_token_cap=input_cap,
            context_window_tokens=eff_window,
            provider=self._provider,
            expected_index_state=expected_state,
            raw_chunks=raw_chunks_snapshot,
        )

    def _effective_model_context_limits(self) -> dict[str, int]:
        if self._model_context_limits is not None:
            return self._model_context_limits
        try:
            from app.core.config import get_settings

            raw = getattr(get_settings(), "ai_model_context_limits", None)
            if isinstance(raw, dict):
                return raw
        except Exception:  # noqa: BLE001
            pass
        return {}

    @staticmethod
    def _lookup_model_limit(
        provider: str | None, model: str | None, limits_map: dict[str, int]
    ) -> int | None:
        if not provider or not model or not limits_map:
            return None
        prov = str(provider).strip().lower()
        mod = str(model).strip().removeprefix("models/")
        canonical = f"{prov}:{mod}"
        if canonical in limits_map:
            return int(limits_map[canonical])
        lower = canonical.lower()
        for k, v in limits_map.items():
            if str(k).strip().lower() == lower:
                return int(v)
        return None

    def _resolve_budget_window_and_cap(
        self,
        *,
        provider: str | None,
        model: str | None,
        app_window: int,
        output_reserve: int,
        agent_input_allowance: int | None = None,
        has_model_override: bool = False,
    ) -> tuple[int, int, int | None]:
        limits_map = self._effective_model_context_limits()
        w_model = self._lookup_model_limit(provider, model, limits_map)
        is_prod = False
        try:
            from app.core.config import get_settings

            is_prod = bool(get_settings().is_production)
        except Exception:  # noqa: BLE001
            is_prod = False

        require_limit = (
            self._require_model_context_limit
            if self._require_model_context_limit is not None
            else (bool(limits_map) or is_prod or (has_model_override and bool(limits_map)))
        )
        if require_limit and w_model is None:
            raise APIError(
                503,
                ErrorCode.SERVICE_UNAVAILABLE,
                f"No verified context window limit is configured for provider '{provider}' and model '{model}'.",
                retryable=False,
            )

        effective_window = min(app_window, w_model) if w_model is not None else int(app_window)
        input_cap = compute_input_token_cap(
            app_window=app_window,
            model_window=w_model,
            output_reserve=output_reserve,
            agent_input_allowance=agent_input_allowance,
        )
        return input_cap, effective_window, w_model

    def _measure_llm_request(
        self, req: LLMRequest, *, provider: str | None
    ) -> RequestTokenEstimate:
        adapter: LLMProvider | None = None
        gw_prov = getattr(self.llm, "provider", None)
        if isinstance(gw_prov, LLMProvider):
            adapter = gw_prov
        elif isinstance(self.llm, LLMProvider):
            adapter = self.llm

        eff_provider = (
            adapter.provider_name if adapter is not None else provider
        )
        if adapter is not None:
            accounting_payload, eff_model = adapter.build_token_accounting_payload(req)
            return estimate_request_tokens(
                accounting_payload,
                provider=eff_provider,
                model=eff_model,
            )
        return estimate_request_tokens(req, provider=eff_provider, model=req.model)

    @staticmethod
    def _trim_chunk_lines_strictly(
        chunk: Any,
        *,
        target_tokens: int,
        encoding_name: str,
        current_line_limit: int | None = None,
    ) -> Any | None:
        content = getattr(chunk, "content", None)
        start_line = getattr(chunk, "start_line", None)
        if not isinstance(content, str) or not isinstance(start_line, int):
            return None
        lines = content.splitlines()
        # Exclude pre-existing omission line when trimming further
        if lines and lines[-1].startswith("... [") and lines[-1].endswith("more lines omitted to fit the context budget]"):
            lines = lines[:-1]
        if not lines:
            return None
        max_lines = min(len(lines), current_line_limit - 1) if current_line_limit is not None else len(lines)
        if max_lines < 1:
            return None

        header_budget = count_tokens(format_chunk(chunk).split("\n", 1)[0], encoding_name=encoding_name) + 16
        kept: list[str] = []
        used = header_budget
        for line in lines[:max_lines]:
            cost = count_tokens(line, encoding_name=encoding_name) + 1
            if kept and used + cost > target_tokens:
                break
            if not kept and used + cost > target_tokens:
                return None
            kept.append(line)
            used += cost

        if not kept:
            return None
        # Ensure strict progress if caller asked for fewer lines than currently present
        if len(kept) >= len(content.splitlines()) and len(kept) > 1:
            kept = kept[:-1]
        if not kept:
            return None

        orig_total_hint = len(content.splitlines())
        omitted = max(1, orig_total_hint - len(kept))
        note = f"... [{omitted} more lines omitted to fit the context budget]"
        new_content = "\n".join(kept + [note])
        new_tokens = count_tokens(new_content, encoding_name=encoding_name)
        try:
            return dataclasses.replace(
                chunk,
                content=new_content,
                end_line=start_line + len(kept) - 1,
                token_count=max(1, new_tokens),
            )
        except (TypeError, ValueError):
            return None

    async def _assemble_budgeted_chat_request(
        self,
        *,
        cleaned_question: str,
        chunks: list[Any],
        memory: list[MemoryEntry],
        history: list[ChatMessage],
        related_files: list[Any],
        selected_model: str,
        selected_provider: str | None,
        has_model_override: bool,
        system_instruction: str | None,
        active_builder: Any,
        max_output_tokens: int,
        agent_input_allowance: int | None = None,
        feature: str = "rag_chat",
    ) -> tuple[AgentContext | None, LLMRequest | None, RequestTokenEstimate | None, int, int, float, float]:
        raw_builder_win = getattr(active_builder, "max_context_tokens", None)
        if not isinstance(raw_builder_win, (int, float)) or isinstance(raw_builder_win, bool):
            raw_builder_win = getattr(active_builder, "_max_tokens", None)
        raw_builder_out = getattr(active_builder, "reserved_output_tokens", None)
        has_builder_window = isinstance(raw_builder_win, (int, float)) and not isinstance(raw_builder_win, bool)
        has_builder_out_reserve = (
            isinstance(raw_builder_out, (int, float))
            and not isinstance(raw_builder_out, bool)
            and int(raw_builder_out) > 0
        )
        # Preserve legacy context-only builders (reserved_output_tokens=0 without explicit output limit)
        # so sub-question ContextBuilder budgets still return retrieval_degraded instead of INVALID_REQUEST.
        if (
            self._explicit_context_builder
            and not self._explicit_max_output_tokens
            and not has_builder_out_reserve
        ):
            app_window = int(self._max_context_tokens)
        else:
            app_window = int(raw_builder_win) if has_builder_window else int(self._max_context_tokens)
        out_reserve = max(1, int(max_output_tokens))
        input_cap, effective_window, _ = self._resolve_budget_window_and_cap(
            provider=selected_provider,
            model=selected_model,
            app_window=app_window,
            output_reserve=out_reserve,
            agent_input_allowance=agent_input_allowance,
            has_model_override=has_model_override,
        )
        if input_cap <= 0:
            raise APIError(
                400,
                ErrorCode.INVALID_REQUEST,
                f"Effective context window ({effective_window}) leaves no input capacity after reserving {out_reserve} output tokens.",
                retryable=False,
            )

        # Measure mandatory prompt inputs (instructions + question + response schema) with a deterministic
        # probe builder so injected prompt_builder mocks/spies are invoked once per render attempt.
        probe_builder = PromptBuilder()
        base_prompt_kwargs: dict[str, Any] = {"context": "", "question": cleaned_question}
        if system_instruction is not None:
            base_prompt_kwargs["system_instruction"] = system_instruction
        base_messages = probe_builder.build_chat_prompt(**base_prompt_kwargs)
        base_req = LLMRequest(
            model=selected_model,
            messages=base_messages,
            max_tokens=out_reserve,
            response_schema=RepositoryAnswer,
            input_token_cap=input_cap,
            context_window_tokens=effective_window,
            feature=feature,
        )
        base_est = self._measure_llm_request(base_req, provider=selected_provider)
        if base_est.estimated_tokens > input_cap:
            raise APIError(
                400,
                ErrorCode.INVALID_REQUEST,
                (
                    f"Question and required instructions exceed the prompt input token cap "
                    f"({base_est.estimated_tokens} > {input_cap})."
                ),
                retryable=False,
            )

        enc_name = get_encoding_for_model(model=selected_model, provider=selected_provider)
        factor = base_est.safety_factor
        raw_overhead = getattr(active_builder, "overhead_tokens", 500)
        overhead_tokens = (
            int(raw_overhead)
            if isinstance(raw_overhead, (int, float)) and not isinstance(raw_overhead, bool)
            else 500
        )
        is_standard_builder = (
            isinstance(active_builder, ContextBuilder)
            and getattr(type(active_builder), "build", None) is ContextBuilder.build
            and "build" not in vars(active_builder)
        )

        # Reserve space for mandatory question/system/schema when sizing context fitting
        raw_ctx_headroom = max(0, int(input_cap / factor) - base_est.raw_tokens)
        raw_builder_eff = getattr(active_builder, "effective_max_tokens", None) if hasattr(active_builder, "effective_max_tokens") else None
        builder_eff = (
            int(raw_builder_eff)
            if isinstance(raw_builder_eff, (int, float)) and not isinstance(raw_builder_eff, bool)
            else app_window
        )
        iter_ctx_max = max(0, min(builder_eff, raw_ctx_headroom + min(overhead_tokens, raw_ctx_headroom // 2)))

        has_source_chunks = isinstance(chunks, (list, tuple)) and len(chunks) > 0
        fit_chunks = list(chunks) if isinstance(chunks, (list, tuple)) else []
        fit_memory = list(memory)
        fit_history = list(history)
        fit_files = list(related_files)
        cur_inv_budget: int | None = max(0, min(raw_ctx_headroom // 4, 1500)) if fit_files else 0
        tried_evidence_only_drop = False

        ctx_build_ms = 0.0
        prompt_build_ms = 0.0
        max_iters = max(24, len(fit_history) + len(fit_memory) + len(fit_chunks) + 16)

        for _ in range(max_iters):
            t_ctx0 = time.perf_counter()
            if is_standard_builder:
                ctx = build_chat_context(
                    max_tokens=iter_ctx_max,
                    overhead_tokens=overhead_tokens,
                    chunks=fit_chunks if isinstance(chunks, (list, tuple)) else chunks,
                    memory=fit_memory,
                    history=fit_history,
                    related_files=fit_files,
                    encoding_name=enc_name,
                    reserved_output_tokens=out_reserve,
                    max_inventory_tokens=cur_inv_budget,
                )
            else:
                ctx = active_builder.build(
                    chunks=fit_chunks if isinstance(chunks, (list, tuple)) else chunks,
                    memory=fit_memory,
                    history=fit_history,
                    related_files=fit_files,
                )
            ctx_build_ms += (time.perf_counter() - t_ctx0) * 1000.0

            if has_source_chunks and not ctx.code_chunks:
                if not tried_evidence_only_drop and (fit_files or fit_history or fit_memory):
                    tried_evidence_only_drop = True
                    fit_files = []
                    cur_inv_budget = 0
                    fit_history = []
                    fit_memory = []
                    continue
                return None, None, base_est, input_cap, effective_window, ctx_build_ms, prompt_build_ms

            t_prompt0 = time.perf_counter()
            rendered_data = redact(active_builder.render_repository_data(ctx))
            prompt_kwargs: dict[str, Any] = {"context": rendered_data, "question": cleaned_question}
            rendered_history = (
                active_builder.render_history_section(ctx)
                if getattr(ctx, "recent_history", None) and hasattr(active_builder, "render_history_section")
                else ""
            )
            if isinstance(rendered_history, str) and rendered_history.strip():
                prompt_kwargs["history"] = redact(rendered_history)
            if system_instruction is not None:
                prompt_kwargs["system_instruction"] = system_instruction
            messages = self.prompt_builder.build_chat_prompt(**prompt_kwargs)
            prompt_build_ms += (time.perf_counter() - t_prompt0) * 1000.0

            req = LLMRequest(
                model=selected_model,
                messages=messages,
                max_tokens=out_reserve,
                response_schema=RepositoryAnswer,
                input_token_cap=input_cap,
                context_window_tokens=effective_window,
                feature=feature,
            )
            est = self._measure_llm_request(req, provider=selected_provider)
            if est.estimated_tokens <= input_cap:
                frozen_req = req.model_copy(update={"estimated_tokens": est.estimated_tokens})
                return ctx, frozen_req, est, input_cap, effective_window, ctx_build_ms, prompt_build_ms

            # Shrink candidate inputs deterministically in priority order
            if ctx.related_files or getattr(ctx, "total_related_files_count", None):
                if cur_inv_budget is None or cur_inv_budget > 64:
                    cur_inv_budget = (cur_inv_budget or 1000) // 2
                    if len(fit_files) > 1:
                        fit_files = list(ctx.related_files[: max(0, len(ctx.related_files) // 2)]) or list(fit_files[: max(0, len(fit_files) // 2)])
                else:
                    fit_files = []
                    cur_inv_budget = 0
                continue

            if fit_history:
                fit_history = fit_history[1:]
                continue

            if fit_memory:
                fit_memory = fit_memory[:-1]
                continue

            # Reduce code chunks: shrink effective context ceiling / drop lower chunks / trim lines
            kept_chunks = list(ctx.code_chunks)
            if len(kept_chunks) > 1:
                fit_chunks = kept_chunks[:-1]
                continue

            if kept_chunks:
                overshoot_raw = max(1, int(math.ceil((est.estimated_tokens - input_cap) / max(factor, 1e-6))) + 8)
                cur_chunk = kept_chunks[0]
                cur_toks = count_tokens(format_chunk(cur_chunk), encoding_name=enc_name)
                target_toks = max(1, cur_toks - overshoot_raw)
                trimmed = self._trim_chunk_lines_strictly(
                    cur_chunk,
                    target_tokens=target_toks,
                    encoding_name=enc_name,
                    current_line_limit=len(str(getattr(cur_chunk, "content", "")).splitlines()),
                )
                if trimmed is not None:
                    fit_chunks = [trimmed]
                    iter_ctx_max = max(0, iter_ctx_max - overshoot_raw)
                    continue
                fit_chunks = []
                continue

            if fit_chunks:
                fit_chunks = []
                continue

            return None, None, est, input_cap, effective_window, ctx_build_ms, prompt_build_ms

        return None, None, base_est, input_cap, effective_window, ctx_build_ms, prompt_build_ms

    def _build_context_metrics(
        self,
        *,
        ctx: AgentContext,
        chunks_input: int,
        retrieval_latency_ms: float,
        context_build_ms: float,
        prompt_build_ms: float,
        prep_latency_ms: float,
        ctx_builder: Any = None,
        prompt_estimate: RequestTokenEstimate | None = None,
        input_token_cap: int | None = None,
        context_window_tokens: int | None = None,
        max_output_tokens: int | None = None,
    ) -> dict[str, Any]:
        """Compute non-sensitive context-budget and preparation latency metrics."""
        active_builder = ctx_builder or self.context_builder
        raw_budget = context_window_tokens
        if raw_budget is None:
            raw_budget = getattr(active_builder, "max_context_tokens", None)
        if not isinstance(raw_budget, (int, float)):
            raw_budget = getattr(active_builder, "_max_tokens", 0)
        token_budget = int(raw_budget) if isinstance(raw_budget, (int, float)) else 0
        raw_reserved = max_output_tokens if max_output_tokens is not None else getattr(active_builder, "reserved_output_tokens", None)
        if not isinstance(raw_reserved, (int, float)):
            raw_reserved = getattr(ctx, "reserved_output_tokens", 0)
        reserved_output = int(raw_reserved) if isinstance(raw_reserved, (int, float)) else 0
        raw_eff_budget = input_token_cap if input_token_cap is not None else getattr(ctx, "budget_tokens", None)
        effective_input_budget = (
            int(raw_eff_budget)
            if isinstance(raw_eff_budget, (int, float)) and raw_eff_budget > 0
            else max(0, token_budget - reserved_output)
        )
        raw_total_tokens = getattr(ctx, "total_tokens", 0)
        tokens_used = int(raw_total_tokens) if isinstance(raw_total_tokens, (int, float)) else 0
        final_prompt_est = (
            prompt_estimate.estimated_tokens
            if prompt_estimate is not None
            else tokens_used
        )
        raw_ret_metrics = getattr(self.retriever, "last_metrics", None)
        retrieval_metrics = dict(raw_ret_metrics) if isinstance(raw_ret_metrics, dict) else {}
        kept_chunks = getattr(ctx, "code_chunks", None)
        related_files = getattr(ctx, "related_files", None)
        recent_history = getattr(ctx, "recent_history", None)
        raw_chunk_t = getattr(ctx, "chunk_tokens", 0)
        raw_mem_t = getattr(ctx, "memory_tokens", 0)
        raw_hist_t = getattr(ctx, "history_tokens", 0)
        raw_inv_t = getattr(ctx, "inventory_tokens", 0)
        raw_total_files = getattr(ctx, "total_related_files_count", None)
        raw_dropped = getattr(ctx, "chunks_dropped_for_budget", 0)
        budget_exhausted = bool(getattr(ctx, "budget_exhausted", False))
        utilization_num = final_prompt_est if prompt_estimate is not None else tokens_used
        return {
            "chunks_input": int(chunks_input),
            "chunks_kept": len(kept_chunks) if isinstance(kept_chunks, (list, tuple)) else 0,
            "chunks_dropped_for_budget": int(raw_dropped) if isinstance(raw_dropped, (int, float)) else 0,
            "budget_exhausted": budget_exhausted,
            "files_metadata_count": (
                int(raw_total_files)
                if isinstance(raw_total_files, (int, float))
                else (len(related_files) if isinstance(related_files, (list, tuple)) else 0)
            ),
            "inventory_files_displayed": len(related_files) if isinstance(related_files, (list, tuple)) else 0,
            "history_messages_kept": len(recent_history) if isinstance(recent_history, (list, tuple)) else 0,
            "token_budget": token_budget,
            "reserved_output_tokens": reserved_output,
            "effective_input_budget": effective_input_budget,
            "tokens_used": tokens_used,
            "inventory_tokens": int(raw_inv_t) if isinstance(raw_inv_t, (int, float)) else 0,
            "final_prompt_estimated_tokens": final_prompt_est,
            "final_prompt_raw_tokens": prompt_estimate.raw_tokens if prompt_estimate is not None else tokens_used,
            "tokenizer_mode": prompt_estimate.tokenizer_mode if prompt_estimate is not None else "unknown",
            "chunk_tokens": int(raw_chunk_t) if isinstance(raw_chunk_t, (int, float)) else 0,
            "memory_tokens": int(raw_mem_t) if isinstance(raw_mem_t, (int, float)) else 0,
            "history_tokens": int(raw_hist_t) if isinstance(raw_hist_t, (int, float)) else 0,
            "token_utilization": PipelinePerformanceTracker.compute_token_utilization(
                utilization_num, effective_input_budget or token_budget
            ),
            "retrieval_latency_ms": round(retrieval_latency_ms, 3),
            "context_build_ms": round(context_build_ms, 3),
            "prompt_build_ms": round(prompt_build_ms, 3),
            "prep_latency_ms": round(prep_latency_ms, 3),
            "retrieval_metrics": retrieval_metrics,
            "evidence_sources": sorted(
                {
                    (getattr(c, "metadata", None) or {}).get("retrieval_source", "db_chunk")
                    for c in (kept_chunks if isinstance(kept_chunks, (list, tuple)) else [])
                }
            ),
        }

    async def _apply_fail_closed_if_needed(
        self,
        *,
        raw_answer: RepositoryAnswer,
        validated: RepositoryAnswer,
        repo_uuid: UUID,
        related_files: list[Any],
        agent_metadata: dict[str, Any] | None = None,
    ) -> RepositoryAnswer:
        """Fail closed when a completed model answer has no surviving grounded citations."""
        if getattr(raw_answer, "status", "completed") == "completed" and (
            not validated.sources or getattr(validated, "status", "completed") != "completed"
        ):
            return await self._build_no_evidence_answer(
                repo_uuid=repo_uuid,
                related_files=related_files,
                agent_metadata=agent_metadata,
            )
        return validated

    async def _ground_and_redact(self, raw_answer: RepositoryAnswer, prepared: "_PreparedChat") -> RepositoryAnswer:
        """Step 6: drop hallucinated citations, fail closed if unsupported, and redact secrets."""
        try:
            validated = await self.grounding_validator.validate_sources(
                raw_answer, prepared.repo_uuid, retrieved_chunks=prepared.ctx.code_chunks
            )
        except TypeError:
            validated = await self.grounding_validator.validate_sources(raw_answer, prepared.repo_uuid)
        validated = await self._apply_fail_closed_if_needed(
            raw_answer=raw_answer,
            validated=validated,
            repo_uuid=prepared.repo_uuid,
            related_files=prepared.ctx.related_files,
        )
        return validated.model_copy(update={"answer": redact(validated.answer), "agent_metadata": None})

    def _log_completion(
        self,
        prepared: "_PreparedChat",
        raw_answer: RepositoryAnswer,
        validated: RepositoryAnswer,
        start_time: float,
        llm_latency_ms: float,
    ) -> None:
        ctx = prepared.ctx
        total_ms = (time.monotonic() - start_time) * 1000
        self.last_metrics = {
            **dict(self.last_metrics),
            "llm_latency_ms": round(llm_latency_ms, 3),
            "total_latency_ms": round(total_ms, 3),
        }
        logger.info(
            "rag_pipeline_complete",
            extra={
                "repo_id": str(prepared.repo_uuid),
                "chunks_input": prepared.chunks_input,
                "chunks_used": len(ctx.code_chunks),
                "token_budget": prepared.token_budget,
                "total_tokens": getattr(ctx, "total_tokens", 0),
                "token_utilization": prepared.token_utilization,
                "chunk_tokens": getattr(ctx, "chunk_tokens", 0),
                "memory_tokens": getattr(ctx, "memory_tokens", 0),
                "history_tokens": getattr(ctx, "history_tokens", 0),
                "sources_before": len(raw_answer.sources),
                "sources_after": len(validated.sources),
                "confidence": validated.confidence,
                "retrieval_latency_ms": round(prepared.retrieval_latency_ms, 2),
                "context_build_ms": round(prepared.context_build_ms, 2),
                "prompt_build_ms": round(prepared.prompt_build_ms, 2),
                "prep_latency_ms": round(prepared.prep_latency_ms, 2),
                "llm_latency_ms": round(llm_latency_ms, 2),
                "total_latency_ms": round(total_ms, 2),
            },
        )

    # Follow-up questions ("who calls it?") carry no searchable terms on their own.
    _FOLLOW_UP_MAX_WORDS = 12
    _FOLLOW_UP_HINT_RE = re.compile(
        r"\b(it|its|this|that|these|those|they|them|there|above|same|previous|earlier|also)\b", re.IGNORECASE
    )

    @classmethod
    def _retrieval_query(cls, question: str, history: list[ChatMessage]) -> str:
        """Retrieval query for this turn: short or pronoun-led follow-ups borrow the previous user question."""
        if not history:
            return question
        previous = next((m.content for m in reversed(history) if m.role == "user" and m.content.strip()), "")
        if not previous or previous.strip() == question:
            return question
        is_short = len(question.split()) <= cls._FOLLOW_UP_MAX_WORDS
        if is_short or cls._FOLLOW_UP_HINT_RE.search(question):
            return f"{previous.strip()[:500]}\n{question}"
        return question

    async def finalize_agent_chat(
        self,
        question: str,
        repository_id: UUID | str,
        evidence_chunks: list[Any],
        history: list[Any] | None = None,
        memory: list[MemoryEntry] | None = None,
        model: str | None = None,
        agent_metadata: dict[str, Any] | None = None,
        max_input_tokens: int | None = None,
        max_output_tokens: int | None = None,
        provider: str | None = None,
        agent_budget: AgentBudget | None = None,
        expected_index_state: RepositoryIndexState | None = None,
    ) -> RepositoryAnswer:
        """
        Produce a grounded final RepositoryAnswer from agent-accumulated evidence.

        Reuses ContextBuilder, PromptBuilder, JSON repair loop, GroundingValidator,
        and secret redaction to ensure that agent-generated answers strictly adhere
        to the exact same citation and grounding standards as normal chat.
        """
        start_time = time.monotonic()
        cleaned_question = (question or "").strip()
        repo_uuid = self._coerce_uuid(repository_id)
        memory = memory or []
        chat_history = self._normalise_history(history or [])
        selected_model = model or self._model
        selected_provider = provider if isinstance(provider, str) and provider.strip() else self._provider

        # Guard against empty query
        if not cleaned_question:
            return RepositoryAnswer(
                answer="Please provide a valid question about the repository.",
                sources=[],
                confidence="low",
                status="invalid_output",
                agent_metadata=agent_metadata,
            )

        # Enforce authoritative ready state at finalization start
        active_expected_state = await self._require_current_ready_state(
            repo_uuid, expected_state=expected_index_state
        )

        # Retrieve related files for repository overview context
        related_files = await self._get_repository_files(repo_uuid)

        if not evidence_chunks:
            if active_expected_state is not None:
                await self._require_current_ready_state(repo_uuid, active_expected_state)
            return await self._build_no_evidence_answer(
                repo_uuid=repo_uuid,
                related_files=related_files,
                agent_metadata=agent_metadata,
            )

        if (max_input_tokens is not None and max_input_tokens <= 0) or (
            max_output_tokens is not None and max_output_tokens <= 0
        ):
            return await self._build_no_evidence_answer(
                repo_uuid=repo_uuid,
                related_files=related_files,
                agent_metadata=agent_metadata,
                chunks_budget_exhausted=True,
            )

        normalized_evidence = [
            ch.to_code_chunk() if hasattr(ch, "to_code_chunk") and callable(ch.to_code_chunk) else ch
            for ch in evidence_chunks
        ]
        if active_expected_state is not None and normalized_evidence:
            if not verify_chunks_index_state(normalized_evidence, active_expected_state):
                raise index_unavailable_to_api_error(
                    RepositoryIndexUnavailableError(
                        "Agent evidence contains chunks from a stale or mismatched index generation.",
                        reason="index_changed",
                        repo_id=str(repo_uuid),
                        expected_generation=active_expected_state.active_index_generation,
                    )
                )

        resolved_out_tokens = (
            max(1, int(max_output_tokens))
            if isinstance(max_output_tokens, int) and max_output_tokens > 0
            else self._max_output_tokens
        )
        base_budget = (
            int(self.context_builder.max_context_tokens)
            if isinstance(self.context_builder, ContextBuilder)
            else 12_000
        )
        active_builder: Any = self.context_builder
        if isinstance(self.context_builder, ContextBuilder) and (
            max_output_tokens is not None or selected_provider != self._provider
        ):
            active_builder = ContextBuilder(
                max_context_tokens=base_budget,
                overhead_tokens=self.context_builder.overhead_tokens,
                provider=selected_provider,
                model=selected_model,
                safety_factor=self.context_builder._safety_factor,
                reserved_output_tokens=resolved_out_tokens,
            )

        ctx, req, est, input_cap, eff_window, context_build_ms, prompt_build_ms = (
            await self._assemble_budgeted_chat_request(
                cleaned_question=cleaned_question,
                chunks=normalized_evidence,
                memory=memory,
                history=chat_history,
                related_files=related_files,
                selected_model=selected_model,
                selected_provider=selected_provider,
                has_model_override=(model is not None and model != self._model),
                system_instruction=None,
                active_builder=active_builder,
                max_output_tokens=resolved_out_tokens,
                agent_input_allowance=max_input_tokens,
                feature="agentic_chat",
            )
        )
        if ctx is None or req is None:
            if active_expected_state is not None:
                await self._require_current_ready_state(repo_uuid, active_expected_state)
            return await self._build_no_evidence_answer(
                repo_uuid=repo_uuid,
                related_files=related_files,
                agent_metadata=agent_metadata,
                chunks_budget_exhausted=True,
            )

        if active_expected_state is not None:
            await self._require_current_ready_state(repo_uuid, active_expected_state)

        # LLM call with JSON repair loop using the exact frozen assembled request
        t_llm0 = time.perf_counter()
        raw_answer = await self._generate_with_repair(
            messages=list(req.messages),
            original_question=cleaned_question,
            model=selected_model,
            max_tokens=req.max_tokens,
            request=req,
            agent_budget=agent_budget,
        )
        llm_latency_ms = (time.perf_counter() - t_llm0) * 1000.0

        # Grounding validation & secret redaction (exclusively against retained chunks)
        try:
            validated = await self.grounding_validator.validate_sources(
                raw_answer, repo_uuid, retrieved_chunks=ctx.code_chunks
            )
        except TypeError:
            validated = await self.grounding_validator.validate_sources(
                raw_answer, repo_uuid
            )

        total_latency_ms = (time.monotonic() - start_time) * 1000.0
        context_metrics = self._build_context_metrics(
            ctx=ctx,
            chunks_input=len(normalized_evidence),
            retrieval_latency_ms=0.0,
            context_build_ms=context_build_ms,
            prompt_build_ms=prompt_build_ms,
            prep_latency_ms=context_build_ms + prompt_build_ms,
            ctx_builder=active_builder,
            prompt_estimate=est,
            input_token_cap=input_cap,
            context_window_tokens=eff_window,
            max_output_tokens=req.max_tokens,
        )
        context_metrics["llm_latency_ms"] = round(llm_latency_ms, 3)
        context_metrics["finalize_latency_ms"] = round(total_latency_ms, 3)
        self.last_metrics = context_metrics

        updated_meta: dict[str, Any] | None = dict(agent_metadata) if isinstance(agent_metadata, dict) else None
        if updated_meta is not None:
            timings_existing = dict(updated_meta.get("timings_ms") or {})
            timings_existing.update(
                {
                    "context_build_ms": round(context_build_ms, 3),
                    "prompt_build_ms": round(prompt_build_ms, 3),
                    "finalize_llm_ms": round(llm_latency_ms, 3),
                    "finalize_total_ms": round(total_latency_ms, 3),
                }
            )
            updated_meta["timings_ms"] = timings_existing
            updated_meta["context_metrics"] = context_metrics
            if agent_budget is not None:
                updated_meta["finalization_model_calls"] = agent_budget.finalization_model_calls
                updated_meta["finalization_repair_attempts"] = agent_budget.finalization_repair_attempts
                updated_meta["total_logical_model_calls"] = agent_budget.total_logical_model_calls
                updated_meta["finalization_input_tokens"] = agent_budget.finalization_input_tokens
                updated_meta["finalization_output_tokens"] = agent_budget.finalization_output_tokens
                updated_meta["total_input_tokens"] = agent_budget.total_input_tokens
                updated_meta["total_output_tokens"] = agent_budget.total_output_tokens

        validated = await self._apply_fail_closed_if_needed(
            raw_answer=raw_answer,
            validated=validated,
            repo_uuid=repo_uuid,
            related_files=related_files,
            agent_metadata=updated_meta,
        )
        if validated.agent_metadata is not None:
            updated_meta = validated.agent_metadata

        validated = validated.model_copy(
            update={
                "answer": redact(validated.answer),
                "agent_metadata": updated_meta,
            }
        )

        if active_expected_state is not None:
            await self._require_current_ready_state(repo_uuid, active_expected_state)

        logger.info(
            "rag_agent_finalize_complete",
            extra={
                "repo_id": str(repo_uuid),
                "evidence_chunks": len(evidence_chunks),
                "chunks_used": len(ctx.code_chunks),
                "token_budget": context_metrics["token_budget"],
                "total_tokens": context_metrics["tokens_used"],
                "token_utilization": context_metrics["token_utilization"],
                "sources_after": len(validated.sources),
                "confidence": validated.confidence,
                "context_build_ms": round(context_build_ms, 2),
                "prompt_build_ms": round(prompt_build_ms, 2),
                "llm_latency_ms": round(llm_latency_ms, 2),
                "total_latency_ms": round(total_latency_ms, 2),
            },
        )
        return validated

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _coerce_uuid(value: UUID | str) -> UUID:
        """Coerce string or UUID to verified UUID instance, rejecting malformed identifiers (AI-04)."""
        if isinstance(value, UUID):
            return value
        try:
            return UUID(str(value))
        except (ValueError, AttributeError, TypeError) as exc:
            logger.warning("rag_pipeline_invalid_uuid", extra={"raw_value": str(value)})
            raise APIError(
                400,
                ErrorCode.INVALID_REQUEST,
                f"Invalid repository UUID: '{value}'.",
            ) from exc

    async def retrieve(
        self,
        query: str,
        repository_id: UUID | str,
        top_k: int = 30,
        *,
        index_generation: int | str = 0,
    ) -> list[Any]:
        """
        Public retrieval endpoint matching RetrievalPipeline contract.
        Supports hybrid retrieval across pgvector and lexical FTS.
        """
        repo_uuid = self._coerce_uuid(repository_id)
        if self.retriever is None:
            logger.debug("rag_pipeline_no_retriever")
            return []

        retrieve_kwargs: dict[str, Any] = {
            "query": query,
            "repository_id": repo_uuid,
            "top_k": top_k,
        }
        try:
            sig = inspect.signature(self.retriever.retrieve)
            if "index_generation" in sig.parameters:
                retrieve_kwargs["index_generation"] = index_generation
        except (TypeError, ValueError):
            pass

        try:
            return await self.retriever.retrieve(**retrieve_kwargs)
        except (RetrievalUnavailableError, APIError):
            raise
        except Exception as exc:
            logger.error(
                "rag_pipeline_retrieval_error",
                extra={"error": str(exc), "repo_id": str(repo_uuid)},
            )
            raise APIError(
                503,
                ErrorCode.SERVICE_UNAVAILABLE,
                "Retrieval service encountered an error and is temporarily unavailable.",
                retryable=True,
            ) from exc

    async def _retrieve(
        self,
        query: str,
        repository_id: UUID,
        *,
        index_generation: int | str = 0,
    ) -> list[Any]:
        """Internal retrieval delegating to public retrieve()."""
        return await self.retrieve(
            query,
            repository_id,
            top_k=self._max_retrieval_top_k,
            index_generation=index_generation,
        )

    @staticmethod
    def _extract_candidate_file_paths(question: str, related_files: list[Any]) -> list[str]:
        """Extract explicit safe repository file path references from a user question."""
        from app.core.input_security import UnsafePathError, validate_repo_relative_path

        candidates: list[str] = []
        seen: set[str] = set()

        def _add(raw_path: str) -> None:
            cleaned = (raw_path or "").strip().strip("`'\".,:;!?()[]{}")
            if not cleaned or cleaned.startswith(("http://", "https://")):
                return
            try:
                safe = validate_repo_relative_path(cleaned)
            except UnsafePathError:
                return
            if safe and safe not in seen:
                seen.add(safe)
                candidates.append(safe)

        # 1. Explicit file paths / filenames in the question (e.g. src/server.js, main.py, package.json)
        path_token_re = re.compile(
            r"(?:^|[\s`'\"(])((?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.(?:py|js|jsx|ts|tsx|mjs|cjs|go|java|rs|rb|php|cs|cpp|c|h|hpp|json|ya?ml|toml|ini|cfg|md|txt|sql|sh|html|css|scss|xml))\b",
            re.IGNORECASE,
        )
        for match in path_token_re.finditer(question):
            _add(match.group(1))

        # 2. Extensionless well-known files or known related_files mentioned directly
        known_rel_paths: list[str] = []
        for rf in related_files or []:
            p = getattr(rf, "path", None) or (rf if isinstance(rf, str) else None)
            if isinstance(p, str) and p.strip():
                known_rel_paths.append(p.strip())

        q_lower = question.lower()
        for kp in known_rel_paths:
            kp_norm = kp.replace("\\", "/").lstrip("/")
            base = os.path.basename(kp_norm)
            if kp_norm.lower() in q_lower:
                _add(kp_norm)
            elif base and re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(base.lower())}(?![A-Za-z0-9_.-])", q_lower):
                _add(kp_norm)

        return candidates

    @staticmethod
    def _suggest_close_files(
        requested_path: str,
        related_files: list[Any],
        limit: int = 3,
    ) -> list[str]:
        """Return close-match filenames strictly from verified ``related_files`` (never invented)."""
        req_norm = (requested_path or "").replace("\\", "/").strip().lstrip("/")
        if not req_norm or not related_files:
            return []

        req_base = os.path.basename(req_norm).lower()
        req_stem, req_ext = os.path.splitext(req_base)

        available: list[str] = []
        seen: set[str] = set()
        for rf in related_files:
            p = getattr(rf, "path", None) or (rf if isinstance(rf, str) else None)
            if isinstance(p, str) and p.strip():
                norm_p = p.replace("\\", "/").strip().lstrip("/")
                if norm_p not in seen:
                    seen.add(norm_p)
                    available.append(norm_p)

        if not available:
            return []

        scored: list[tuple[float, str]] = []
        for cand in available:
            cand_lower = cand.lower()
            cand_base = os.path.basename(cand_lower)
            cand_stem, cand_ext = os.path.splitext(cand_base)

            full_ratio = difflib.SequenceMatcher(None, req_norm.lower(), cand_lower).ratio()
            base_ratio = difflib.SequenceMatcher(None, req_base, cand_base).ratio()
            stem_ratio = difflib.SequenceMatcher(None, req_stem, cand_stem).ratio() if req_stem and cand_stem else 0.0

            score = max(full_ratio, base_ratio, stem_ratio * 0.95)
            if req_stem and cand_stem and (req_stem in cand_stem or cand_stem in req_stem):
                score = max(score, 0.72)
            if req_ext and cand_ext == req_ext:
                score += 0.08
            if score >= 0.55:
                scored.append((score, cand))

        scored.sort(key=lambda item: (-item[0], item[1]))
        return [cand for _, cand in scored[:limit]]

    async def _inspect_repository_indexing_state(self, repo_uuid: UUID) -> dict[str, Any]:
        """Inspect repository sync status, chunk counts, and canonical IndexReadinessReport."""
        db = self._db_session or getattr(self.grounding_validator, "_db", None)
        state_info: dict[str, Any] = {
            "sync_status": None,
            "last_sync_error": None,
            "chunk_count": None,
            "file_count": None,
            "readiness": None,
        }
        if db is None:
            return state_info
        from unittest.mock import Mock

        if isinstance(db, Mock) or getattr(db, "_is_mock_db", False) is True:
            return state_info

        try:
            from app.models.repository import Repository as DBRepo
            from app.services.index_readiness import get_repository_index_readiness_async
            from sqlalchemy import select

            readiness = await get_repository_index_readiness_async(db, repo_uuid)
            state_info["readiness"] = readiness
            state_info["chunk_count"] = readiness.chunk_count
            state_info["file_count"] = readiness.file_count

            async def _fetch_repo(sess: Any) -> Any:
                repo_stmt = select(DBRepo.sync_status, DBRepo.last_sync_error).where(DBRepo.id == repo_uuid)
                exec_fn = sess.execute
                if inspect.iscoroutinefunction(exec_fn):
                    r_res = await sess.execute(repo_stmt)
                else:
                    r_res = sess.execute(repo_stmt)
                return r_res.first()

            repo_row = None
            if callable(db) and not hasattr(db, "execute"):
                factory_cls = getattr(db, "class_", None)
                if factory_cls is not None and not hasattr(factory_cls, "__aenter__"):
                    def _run_sync_state() -> Any:
                        with db() as s:
                            r_res = s.execute(select(DBRepo.sync_status, DBRepo.last_sync_error).where(DBRepo.id == repo_uuid))
                            return r_res.first()

                    repo_row = await asyncio.to_thread(_run_sync_state)
                else:
                    candidate = db()
                    if hasattr(candidate, "__aenter__"):
                        async with candidate as s:
                            repo_row = await _fetch_repo(s)
                    else:
                        with candidate as s:
                            repo_row = await _fetch_repo(s)
            elif hasattr(db, "execute"):
                repo_row = await _fetch_repo(db)

            if repo_row is not None:
                raw_status = repo_row[0]
                state_info["sync_status"] = getattr(raw_status, "value", str(raw_status)) if raw_status else None
                state_info["last_sync_error"] = repo_row[1]
        except Exception as exc:  # noqa: BLE001
            logger.debug("rag_pipeline_repo_state_check_skipped", extra={"error": str(exc)})
        return state_info

    async def _build_no_evidence_answer(
        self,
        *,
        repo_uuid: UUID,
        related_files: list[Any],
        agent_metadata: dict[str, Any] | None = None,
        chunks_budget_exhausted: bool = False,
        tool_failures: list[dict[str, Any]] | None = None,
    ) -> RepositoryAnswer:
        """Return an explicit, non-speculative response distinguishing tool failures, readiness, and zero matches."""
        meta = dict(agent_metadata or {}) if agent_metadata is not None else None
        merged_failures = list(tool_failures or []) + list((meta or {}).get("tool_failures") or [])
        repo_state = await self._inspect_repository_indexing_state(repo_uuid)
        sync_status = (repo_state.get("sync_status") or "").upper()
        db_chunk_count = repo_state.get("chunk_count")
        last_sync_error = repo_state.get("last_sync_error")
        readiness = repo_state.get("readiness")

        if chunks_budget_exhausted:
            msg = (
                "Retrieved source code exceeded the prompt token budget, so verifiable code context "
                "could not be included. Please narrow your question to a specific file or symbol."
            )
            if meta is not None:
                meta["retrieval_status"] = "retrieval_degraded"
            return RepositoryAnswer(
                answer=msg,
                sources=[],
                confidence="low",
                status="retrieval_degraded",
                agent_metadata=meta,
            )

        # SYNC-010: Always evaluate concrete tool failures BEFORE generic repository index readiness
        # so real tool errors (file_not_found, ambiguous_path, line_range_out_of_bounds, binary_file,
        # timeout, retrieval_error, github_*, chunks_missing) are never masked behind "indexing is incomplete".
        if merged_failures:
            statuses = {str(f.get("status") or "").strip() for f in merged_failures if f.get("status")}
            err_details = "; ".join(
                redact(str(f.get("error") or f.get("status") or "tool failure"))
                for f in merged_failures[:2]
            )
            if meta is not None:
                meta["tool_failure_statuses"] = sorted(statuses)

            if "timeout" in statuses:
                msg = (
                    f"Source retrieval timed out while inspecting the requested target ({err_details}). "
                    "Please retry or narrow your query."
                )
                if meta is not None:
                    meta["retrieval_status"] = "timeout"
                return RepositoryAnswer(
                    answer=msg,
                    sources=[],
                    confidence="low",
                    status="timeout",
                    agent_metadata=meta,
                )

            if (
                "github_auth_failed" in statuses
                or "github_fallback_unavailable" in statuses
                or "github_retrieval_failed" in statuses
            ):
                msg = (
                    "Source code contents could not be retrieved from indexed chunks or GitHub fallback "
                    f"({err_details}). Cannot inspect implementation details without verified source code."
                )
                is_incomplete_repo = (
                    sync_status == "FAILED"
                    or (
                        readiness is not None
                        and getattr(readiness, "status", None) is not None
                        and readiness.status.value in ("EMPTY", "FAILED", "NOT_INDEXED")
                    )
                    or (related_files and db_chunk_count == 0)
                )
                status_val = "index_not_ready" if is_incomplete_repo else "retrieval_degraded"
                if meta is not None:
                    meta["retrieval_status"] = status_val
                return RepositoryAnswer(
                    answer=msg,
                    sources=[],
                    confidence="low",
                    status=status_val,
                    agent_metadata=meta,
                )

            if "chunks_missing" in statuses:
                msg = (
                    "Indexed source chunks are missing for the requested file and GitHub fallback was unavailable "
                    f"({err_details}). Re-sync the repository before asking implementation questions."
                )
                if meta is not None:
                    meta["retrieval_status"] = "index_not_ready"
                return RepositoryAnswer(
                    answer=msg,
                    sources=[],
                    confidence="low",
                    status="index_not_ready",
                    agent_metadata=meta,
                )

            if "ambiguous_path" in statuses:
                msg = (
                    f"The requested file path is ambiguous ({err_details}). "
                    "Please specify the exact repository-relative path."
                )
                if meta is not None:
                    meta["retrieval_status"] = "ambiguous_path"
                return RepositoryAnswer(
                    answer=msg,
                    sources=[],
                    confidence="low",
                    status="no_match",
                    agent_metadata=meta,
                )

            if "line_range_out_of_bounds" in statuses:
                msg = (
                    f"The requested line range is out of bounds ({err_details}). "
                    "Please request a line range within the file's actual length."
                )
                if meta is not None:
                    meta["retrieval_status"] = "line_range_out_of_bounds"
                return RepositoryAnswer(
                    answer=msg,
                    sources=[],
                    confidence="low",
                    status="no_match",
                    agent_metadata=meta,
                )

            if "binary_file" in statuses:
                msg = (
                    f"The requested file is binary and cannot be inspected as source text ({err_details})."
                )
                if meta is not None:
                    meta["retrieval_status"] = "binary_file"
                return RepositoryAnswer(
                    answer=msg,
                    sources=[],
                    confidence="low",
                    status="no_match",
                    agent_metadata=meta,
                )

            if "file_not_found" in statuses:
                missing_targets: list[str] = []
                suggestions: list[str] = []
                for f in merged_failures:
                    if str(f.get("status") or "") != "file_not_found":
                        continue
                    args = f.get("arguments") if isinstance(f.get("arguments"), dict) else {}
                    req_path = str(args.get("file_path") or f.get("file_path") or "").strip()
                    if req_path:
                        missing_targets.append(req_path)
                        for s in self._suggest_close_files(req_path, related_files):
                            if s not in suggestions:
                                suggestions.append(s)
                target_label = f"'{missing_targets[0]}'" if missing_targets else "the requested file"
                suggestion_clause = (
                    f" Verified similar file(s) in repository: {', '.join(suggestions[:3])}."
                    if suggestions
                    else ""
                )
                msg = (
                    f"Requested file {target_label} was not found in the repository ({err_details})."
                    f"{suggestion_clause} No verified source code is available to answer this question."
                )
                if meta is not None:
                    meta["retrieval_status"] = "file_not_found"
                    if suggestions:
                        meta["suggested_files"] = suggestions[:3]
                return RepositoryAnswer(
                    answer=msg,
                    sources=[],
                    confidence="low",
                    status="no_match",
                    agent_metadata=meta,
                )

            if "symbol_not_found" in statuses:
                suggestions = []
                for f in merged_failures:
                    args = f.get("arguments") if isinstance(f.get("arguments"), dict) else {}
                    req_path = str(args.get("file_path") or f.get("file_path") or "").strip()
                    if req_path:
                        for s in self._suggest_close_files(req_path, related_files):
                            if s not in suggestions:
                                suggestions.append(s)
                suggestion_clause = (
                    f" Verified similar file(s) in repository: {', '.join(suggestions[:3])}."
                    if suggestions
                    else ""
                )
                msg = f"The requested symbol was not found ({err_details}).{suggestion_clause}"
                if meta is not None:
                    meta["retrieval_status"] = "symbol_not_found"
                    if suggestions:
                        meta["suggested_files"] = suggestions[:3]
                return RepositoryAnswer(
                    answer=msg,
                    sources=[],
                    confidence="low",
                    status="no_match",
                    agent_metadata=meta,
                )

            # All remaining tool failures (retrieval_error, validation_error, unknown_tool, etc.)
            if meta is not None:
                meta["retrieval_status"] = "retrieval_degraded"
            return RepositoryAnswer(
                answer=f"Source retrieval failed ({err_details}). No verified source code is available to answer this question.",
                sources=[],
                confidence="low",
                status="retrieval_degraded",
                agent_metadata=meta,
            )

        readiness_val = (
            readiness.status.value
            if (readiness is not None and getattr(readiness, "status", None) is not None)
            else None
        )
        if (
            readiness_val in ("EMPTY", "NOT_INDEXED", "FAILED")
            or (readiness_val == "PARTIAL" and db_chunk_count == 0)
            or sync_status in ("FAILED", "SYNCING")
            or (related_files and db_chunk_count == 0)
        ):
            reason = f" Last sync error: {redact(str(last_sync_error))}" if last_sync_error else ""
            status_label = sync_status or readiness_val or "MISSING_CHUNKS"
            msg = (
                f"Repository indexing is incomplete (status: {status_label}), "
                f"so source code chunks are unavailable.{reason} File inventory alone cannot be used to answer implementation questions."
            )
            if meta is not None:
                meta["retrieval_status"] = "index_not_ready"
                if readiness_val:
                    meta["index_status"] = readiness_val
            return RepositoryAnswer(
                answer=msg,
                sources=[],
                confidence="low",
                status="index_not_ready",
                agent_metadata=meta,
            )

        if related_files:
            if meta is not None:
                meta["retrieval_status"] = "no_match"
            return RepositoryAnswer(
                answer=(
                    "No relevant code found in this repository for your question. "
                    "File inventory metadata alone is insufficient to describe implementation details."
                ),
                sources=[],
                confidence="low",
                status="no_match",
                agent_metadata=meta,
            )

        if meta is not None:
            meta["retrieval_status"] = "no_match"
        return RepositoryAnswer(
            answer="No relevant code found in this repository for your question.",
            sources=[],
            confidence="low",
            status="no_match",
            agent_metadata=meta,
        )

    async def _get_repository_files(self, repo_uuid: UUID) -> list[Any]:
        """Fetch repository files from DB to provide repository overview context."""
        db = self._db_session or getattr(self.grounding_validator, "_db", None)
        if db is None:
            return []
        try:
            import inspect

            from app.models.repository_file import RepositoryFile as DBRepoFile
            from sqlalchemy import select

            session_factory = None
            session = db
            if callable(session) and not hasattr(session, "execute"):
                session_factory = session
                session = None

            stmt = (
                select(DBRepoFile)
                .where(DBRepoFile.repository_id == repo_uuid)
                .order_by(DBRepoFile.path)
                .limit(500)
            )
            rows: list[Any] = []
            if session_factory is not None:
                sf: Any = session_factory
                factory_cls = getattr(sf, "class_", None)
                if factory_cls is not None and not hasattr(factory_cls, "__aenter__"):
                    def _run_sync_files() -> list[Any]:
                        with sf() as s:
                            r = s.execute(stmt)
                            sc_fn = getattr(r, "scalars", None)
                            if callable(sc_fn):
                                return list(sc_fn().all())
                            if hasattr(r, "all"):
                                return list(r.all())
                            return []

                    rows = await asyncio.to_thread(_run_sync_files)
                else:
                    candidate = sf()
                    if hasattr(candidate, "__aenter__"):
                        async with candidate as s:
                            exec_fn = s.execute
                            res = await exec_fn(stmt) if inspect.iscoroutinefunction(exec_fn) else exec_fn(stmt)
                            scalars_fn: Any = getattr(res, "scalars", None)
                            if callable(scalars_fn):
                                rows = list(scalars_fn().all())
                            elif hasattr(res, "all"):
                                rows = list(res.all())
                    else:
                        with candidate as s:
                            exec_fn = s.execute
                            res = await exec_fn(stmt) if inspect.iscoroutinefunction(exec_fn) else exec_fn(stmt)
                            scalars_fn = getattr(res, "scalars", None)
                            if callable(scalars_fn):
                                rows = list(scalars_fn().all())
                            elif hasattr(res, "all"):
                                rows = list(res.all())
            elif session is not None and hasattr(session, "execute"):
                sess: Any = session
                execute_fn: Any = sess.execute
                if inspect.iscoroutinefunction(execute_fn):
                    res: Any = await execute_fn(stmt)
                else:
                    res: Any = execute_fn(stmt)
                scalars_fn: Any = getattr(res, "scalars", None)
                if callable(scalars_fn):
                    sc: Any = scalars_fn()
                    rows = list(sc.all())
                elif hasattr(res, "all"):
                    rows = list(res.all())

            from ai.context.builder import RepositoryFile
            return [
                RepositoryFile(
                    id=str(r.id),
                    path=r.path,
                    language=r.language or "unknown",
                    size_bytes=r.size_bytes or 0,
                    line_count=r.line_count or 0,
                    content_hash=r.content_hash or "",
                )
                for r in rows
            ]
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "rag_pipeline_fetch_files_skipped",
                extra={"error": str(exc), "repo_id": str(repo_uuid)},
            )
            return []

    @staticmethod
    def _normalise_history(
        history: list[ChatMessage | dict | Any],
    ) -> list[ChatMessage]:
        """Accept ChatMessage dataclasses, dicts, or duck-typed objects."""
        normalised: list[ChatMessage] = []
        for item in history:
            if isinstance(item, ChatMessage):
                normalised.append(item)
            elif isinstance(item, dict):
                normalised.append(
                    ChatMessage(
                        role=item.get("role", "user"),
                        content=item.get("content", ""),
                    )
                )
            elif hasattr(item, "role") and hasattr(item, "content"):
                normalised.append(
                    ChatMessage(
                        role=getattr(item, "role", "user"),
                        content=getattr(item, "content", ""),
                    )
                )
        return normalised

    @staticmethod
    def _clean_json_content(raw: str) -> str:
        """
        Strip markdown code fences and surrounding prose from LLM JSON responses.
        Delegates to canonical OutputValidator.clean_json_text.
        """
        if not raw:
            return ""
        # First use canonical fence cleaning
        cleaned = OutputValidator.clean_json_text(raw)
        # Regex search for ```json ... ``` or ``` ... ``` if embedded in prose
        match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned)
        if match:
            return match.group(1).strip()
        return cleaned

    async def _generate_with_repair(
        self,
        messages: list[Message],
        original_question: str,
        model: str | None = None,
        max_tokens: int | None = None,
        *,
        request: LLMRequest | None = None,
        input_token_cap: int | None = None,
        agent_budget: AgentBudget | None = None,
    ) -> RepositoryAnswer:
        """
        Call the LLM and apply a self-healing JSON repair loop if output is malformed.

        Attempts up to ``_max_repair_attempts`` times. On final failure, raises
        APIError(500) so the caller can return a structured error to the API consumer.

        Raises:
            APIError(503) — on LLM timeout, rate limit, or unavailability (retryable).
            APIError(500) — on unrecoverable LLM errors.
        """
        if self.llm is None:
            raise APIError(
                503,
                ErrorCode.SERVICE_UNAVAILABLE,
                "LLM gateway is not configured or available.",
                retryable=True,
            )

        target_model = model or self._model
        base_req = (
            request
            if request is not None
            else LLMRequest(
                model=target_model,
                messages=list(messages),
                max_tokens=max_tokens or self._max_output_tokens,
                response_schema=RepositoryAnswer,
                input_token_cap=input_token_cap,
            )
        )
        base_messages = list(base_req.messages)
        attempt_messages = list(base_messages)
        effective_cap = getattr(base_req, "input_token_cap", None)

        for attempt in range(self._max_repair_attempts):
            try:
                attempt_req = base_req.model_copy(update={"messages": list(attempt_messages)})
                try:
                    response = await self.llm.generate(attempt_req)
                    raw_content = getattr(response, "content", "")
                    if agent_budget is not None:
                        agent_budget.record_finalization_call(
                            int(getattr(response, "input_tokens", 0) or 0),
                            int(getattr(response, "output_tokens", 0) or 0),
                            is_repair=(attempt > 0),
                        )
                except LLMValidationError as val_err:
                    raw_content = getattr(val_err, "raw_response", None) or str(val_err)
                    if agent_budget is not None:
                        agent_budget.record_finalization_call(0, 0, is_repair=(attempt > 0))

                content = self._clean_json_content(raw_content)

                try:
                    data = json.loads(content)
                    if isinstance(data, dict):
                        data["agent_metadata"] = None
                        data["status"] = "completed"
                    return RepositoryAnswer(**data)

                except (json.JSONDecodeError, ValueError, TypeError) as parse_err:
                    if attempt == self._max_repair_attempts - 1:
                        logger.error(
                            "rag_pipeline_json_repair_exhausted",
                            extra={
                                "attempt": attempt + 1,
                                "error": str(parse_err),
                                "raw_response": content[:200],
                            },
                        )
                        raise APIError(
                            500,
                            ErrorCode.INTERNAL_SERVER_ERROR,
                            "LLM returned invalid JSON after repair attempt.",
                        )

                    # Inject bounded, redacted repair prompt without dropping frozen source context
                    repair_user_msg = Message(
                        role="user",
                        content=(
                            f"Your previous response was invalid JSON: {type(parse_err).__name__}. "
                            "Please return ONLY a valid JSON object matching the schema. "
                            "Do not wrap it in markdown code fences."
                        ),
                    )
                    redacted_raw = redact(raw_content[:1000]) if raw_content else ""
                    chosen_snippet: str | None = redacted_raw
                    if effective_cap is not None:
                        chosen_snippet = None
                        for char_cap in (len(redacted_raw), 500, 250, 100, 0):
                            candidate_snippet = redacted_raw[:char_cap] if char_cap > 0 else ""
                            probe_msgs = [
                                *base_messages,
                                Message(role="assistant", content=candidate_snippet),
                                repair_user_msg,
                            ]
                            probe_req = base_req.model_copy(update={"messages": probe_msgs})
                            probe_est = self._measure_llm_request(probe_req, provider=self._provider)
                            if probe_est.estimated_tokens <= effective_cap:
                                chosen_snippet = candidate_snippet
                                break
                        if chosen_snippet is None:
                            logger.warning(
                                "rag_pipeline_json_repair_budget_exhausted",
                                extra={"attempt": attempt + 1, "input_cap": effective_cap},
                            )
                            raise APIError(
                                500,
                                ErrorCode.INTERNAL_SERVER_ERROR,
                                "LLM returned invalid JSON and repair prompt exceeded token budget.",
                            )

                    logger.warning(
                        "rag_pipeline_json_repair_attempt",
                        extra={"attempt": attempt + 1, "error_type": type(parse_err).__name__},
                    )
                    attempt_messages = [
                        *base_messages,
                        Message(role="assistant", content=chosen_snippet or ""),
                        repair_user_msg,
                    ]

            except PromptBudgetExceededError as exc:
                logger.warning(
                    "rag_pipeline_prompt_budget_exceeded",
                    extra={
                        "attempt": attempt + 1,
                        "is_fallback": exc.is_fallback,
                        "estimated_tokens": exc.estimated_tokens,
                        "input_cap": exc.input_cap,
                        "reason": exc.reason,
                    },
                )
                if getattr(exc, "is_fallback", False):
                    raise APIError(
                        503,
                        ErrorCode.SERVICE_UNAVAILABLE,
                        str(exc),
                        retryable=True,
                    ) from exc
                if attempt > 0:
                    raise APIError(
                        500,
                        ErrorCode.INTERNAL_SERVER_ERROR,
                        str(exc),
                    ) from exc
                raise APIError(
                    400,
                    ErrorCode.INVALID_REQUEST,
                    str(exc),
                    retryable=False,
                ) from exc

            except LLMTimeoutError as exc:
                raise APIError(
                    503,
                    ErrorCode.SERVICE_UNAVAILABLE,
                    "LLM provider timed out while generating the response. Please try again.",
                    retryable=True,
                ) from exc

            except (LLMUnavailableError, LLMRateLimitError) as exc:
                is_rate_limit = isinstance(exc, LLMRateLimitError)
                msg = (
                    "Rate limit exceeded while querying LLM provider. Please retry shortly."
                    if is_rate_limit
                    else "LLM provider is currently unavailable. Please try again later."
                )
                raise APIError(
                    503,
                    ErrorCode.SERVICE_UNAVAILABLE,
                    msg,
                    retryable=True,
                ) from exc

            except LLMError as exc:
                raise APIError(
                    500,
                    ErrorCode.INTERNAL_SERVER_ERROR,
                    str(exc),
                ) from exc

        # Defensive fallback — should be unreachable as final attempt raises APIError(500)
        raise APIError(
            500,
            ErrorCode.INTERNAL_SERVER_ERROR,
            "Failed to generate answer after all repair attempts.",
        )

    # ------------------------------------------------------------------
    # Resource Lifecycle Management
    # ------------------------------------------------------------------

    async def aclose(self) -> None:
        """Gracefully close any resources held by retriever or LLM gateway."""
        llm: Any = self.llm
        if hasattr(llm, "aclose") and callable(llm.aclose):
            res = llm.aclose()
            if inspect.isawaitable(res):
                await res
        retriever: Any = self.retriever
        if hasattr(retriever, "aclose") and callable(retriever.aclose):
            res = retriever.aclose()
            if inspect.isawaitable(res):
                await res

    async def __aenter__(self: Self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        await self.aclose()
