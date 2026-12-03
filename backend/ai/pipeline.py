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
import difflib
import inspect
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Protocol, Self, runtime_checkable
from uuid import NAMESPACE_DNS, UUID, uuid5

from opentelemetry import trace

from app.core.errors import APIError, ErrorCode
from app.core.secret_redaction import redact
from app.core.stage_metrics import PipelinePerformanceTracker

from ai.context.builder import AgentContext, ChatMessage, ContextBuilder, MemoryEntry
from ai.context.token_budget import (
    estimate_request_tokens,
    estimate_schema_tokens,
    estimate_tokens,
    resolve_constrained_context_budget,
)
from ai.llm.schemas import (
    LLMError,
    LLMPayloadTooLargeError,
    LLMRateLimitError,
    LLMRequest,
    LLMResponse,
    LLMTimeoutError,
    LLMUnavailableError,
    LLMValidationError,
    Message,
)
from ai.retrieval.base import RetrievalUnavailableError
from ai.schemas.grounding import GroundingValidator
from ai.schemas.output import RepositoryAnswer
from ai.schemas.prompt_builder import PromptBuilder
from ai.schemas.validator import OutputValidator


def _is_mock_db_handle(db: Any) -> bool:
    """Detect synthetic/test-double DB objects structurally without importing test-mock types."""
    if db is None:
        return True
    flag = getattr(db, "_is_mock_db", False)
    return (flag is True) or not isinstance(flag, bool)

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
    chunks: tuple[Any, ...] = ()
    memory: tuple[Any, ...] = ()
    history: tuple[Any, ...] = ()
    related_files: tuple[Any, ...] = ()
    system_instruction: str | None = None
    prompt_overhead_tokens: int = 0


_JSON_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}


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
        model:            Default model identifier for LLM inference (default: 'openai/gpt-oss-120b').
        max_retrieval_top_k: Maximum candidate chunks fetched per retrieval turn.
        max_repair_attempts: Maximum attempts to repair invalid JSON responses.

    Usage::

        pipeline = RAGPipeline(
            retriever=HybridRetriever(...),
            llm_gateway=LLMGateway(provider=GroqProvider(api_keys=["..."])),
        )
        answer = await pipeline.chat(
            question="Where is authentication implemented?",
            repository_id=repo_id,
            history=[],
        )
        # answer.sources → list[SourceReference] pointing to verified real files
    """

    _DEFAULT_TOP_K: int = 30
    _DEFAULT_MODEL: str = "openai/gpt-oss-120b"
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
            provider_default = getattr(
                getattr(llm_gateway, "provider", None), "default_model", None
            )
            if isinstance(provider_default, str) and provider_default.strip():
                self._model = provider_default
            elif settings_obj is not None and isinstance(
                getattr(settings_obj, "active_chat_model", None), str
            ):
                self._model = settings_obj.active_chat_model
            else:
                self._model = model or self._DEFAULT_MODEL
        else:
            self._model = model or self._DEFAULT_MODEL

        resolved_provider = provider if isinstance(provider, str) and provider.strip() else None
        if resolved_provider is None and llm_gateway is not None:
            gw_prov = getattr(
                getattr(llm_gateway, "provider", None), "provider_name", None
            ) or getattr(llm_gateway, "provider_name", None)
            if isinstance(gw_prov, str) and gw_prov.strip():
                resolved_provider = gw_prov.strip()
        if resolved_provider is None and settings_obj is not None:
            cfg_prov = getattr(settings_obj, "ai_primary_provider", None)
            if isinstance(cfg_prov, str) and cfg_prov.strip():
                resolved_provider = cfg_prov.strip()
        self._provider = resolved_provider

        if max_context_tokens is not None:
            resolved_max_ctx = int(max_context_tokens)
        elif settings_obj is not None and isinstance(
            getattr(settings_obj, "ai_max_context_tokens", None), int
        ):
            resolved_max_ctx = int(settings_obj.ai_max_context_tokens)
        else:
            resolved_max_ctx = 12_000

        if max_output_tokens is not None:
            resolved_max_out = max(1, int(max_output_tokens))
        elif settings_obj is not None and isinstance(
            getattr(settings_obj, "ai_max_output_tokens", None), int
        ):
            resolved_max_out = max(1, int(settings_obj.ai_max_output_tokens))
        else:
            resolved_max_out = 2048

        self._max_output_tokens = resolved_max_out
        resolved_tpm_budget = (
            getattr(settings_obj, "groq_tpm_budget", None)
            if settings_obj is not None and resolved_provider == "groq"
            else None
        )
        self._tpm_budget = int(resolved_tpm_budget) if resolved_tpm_budget is not None else None
        if self._tpm_budget is not None:
            tpm_input_ceiling = max(512, self._tpm_budget - resolved_max_out)
            resolved_max_ctx = min(resolved_max_ctx, tpm_input_ceiling)

        if context_builder is not None:
            self.context_builder = context_builder
        else:
            if self._tpm_budget is not None:
                safe_out_reserve = 0
            else:
                safe_out_reserve = resolved_max_out if resolved_max_ctx > resolved_max_out + 512 else 0
            self.context_builder = ContextBuilder(
                max_context_tokens=resolved_max_ctx,
                provider=resolved_provider,
                model=self._model,
                reserved_output_tokens=safe_out_reserve,
            )

        self._max_retrieval_top_k = max_retrieval_top_k
        self._max_repair_attempts = max_repair_attempts
        self._db_session = db_session
        self.last_metrics: dict[str, Any] = {}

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
        start_time = time.perf_counter()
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

        llm_start = time.perf_counter()
        raw_answer = await self._generate_with_repair(
            messages=prepared.messages,
            original_question=prepared.question,
            model=prepared.model,
            prepared=prepared,
        )
        llm_latency_ms = (time.perf_counter() - llm_start) * 1000.0

        validated = await self._ground_and_redact(raw_answer, prepared)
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
        start_time = time.perf_counter()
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
        llm_start = time.perf_counter()
        raw_answer: RepositoryAnswer | None = None
        stream_fn = getattr(self.llm, "generate_stream", None)
        if callable(stream_fn) and inspect.isasyncgenfunction(
            getattr(type(self.llm), "generate_stream", None) or stream_fn
        ):
            extractor = _StreamingAnswerExtractor()
            buffer: list[str] = []
            last_sent = ""
            try:
                req = LLMRequest(
                    model=prepared.model,
                    messages=list(prepared.messages),
                    max_tokens=self._max_output_tokens,
                    response_schema=RepositoryAnswer,
                )
                async for chunk in stream_fn(req):
                    delta = getattr(chunk, "delta", "") or ""
                    if not delta:
                        continue
                    buffer.append(delta)
                    text = extractor.feed(delta)
                    safe = _redact_streaming_text(text)
                    if safe and safe != last_sent:
                        last_sent = safe
                        yield {"event": "answer", "text": safe}
                raw_text = "".join(buffer)
                try:
                    data = json.loads(self._clean_json_content(raw_text))
                    if isinstance(data, dict):
                        data["agent_metadata"] = None
                        data["status"] = "completed"
                    raw_answer = RepositoryAnswer(**data)
                except (json.JSONDecodeError, ValueError, TypeError) as parse_err:
                    logger.warning(
                        "rag_stream_json_invalid_falling_back",
                        extra={"error_type": type(parse_err).__name__},
                    )
            except LLMPayloadTooLargeError as exc:
                if buffer:
                    raise APIError(
                        413,
                        ErrorCode.PAYLOAD_TOO_LARGE,
                        "The prompt and repository context exceed the AI model token limit.",
                        retryable=False,
                    ) from exc
                trimmed = self._rebuild_prepared_for_413(prepared, exc)
                if trimmed is None:
                    raise APIError(
                        413,
                        ErrorCode.PAYLOAD_TOO_LARGE,
                        "The prompt and repository context exceed the AI model token limit. Please ask a shorter question or narrow the context.",
                        retryable=False,
                    ) from exc
                prepared, retry_max_out = trimmed
                raw_answer = await self._generate_with_repair(
                    messages=prepared.messages,
                    original_question=prepared.question,
                    model=prepared.model,
                    max_tokens=retry_max_out,
                )
            except (LLMTimeoutError, LLMUnavailableError, LLMRateLimitError) as exc:
                logger.warning("rag_stream_provider_error_falling_back", extra={"error": str(exc)})
            except LLMError as exc:
                logger.warning("rag_stream_llm_error_falling_back", extra={"error": str(exc)})

        if raw_answer is None:
            raw_answer = await self._generate_with_repair(
                messages=prepared.messages,
                original_question=prepared.question,
                model=prepared.model,
            )
        llm_latency_ms = (time.perf_counter() - llm_start) * 1000.0

        yield {"event": "status", "stage": "grounding"}
        validated = await self._ground_and_redact(raw_answer, prepared)
        self._log_completion(prepared, raw_answer, validated, start_time, llm_latency_ms)
        yield {"event": "done", "answer": validated}

    # ------------------------------------------------------------------
    # Shared chat steps (used by chat and chat_stream)
    # ------------------------------------------------------------------

    def _estimate_chat_prompt_overhead(
        self,
        *,
        question: str,
        system_instruction: str | None = None,
        provider: str | None = None,
        model: str | None = None,
    ) -> int:
        """Estimate fixed chat prompt tokens: system prompt, user question wrapper, and JSON schema."""
        eff_provider = provider if provider is not None else self._provider
        eff_model = model if model is not None else self._model
        sys_text = system_instruction or ""
        if not sys_text:
            try:
                from ai.prompts import load_prompt

                sys_text = load_prompt("chat_system")
            except Exception:  # noqa: BLE001
                sys_text = ""
        return (
            estimate_tokens(sys_text, provider=eff_provider, model=eff_model)
            + estimate_tokens(question, provider=eff_provider, model=eff_model)
            + estimate_schema_tokens(RepositoryAnswer, provider=eff_provider, model=eff_model)
            + 48
        )

    def _build_messages_for_context(
        self,
        *,
        ctx: AgentContext,
        question: str,
        system_instruction: str | None = None,
        builder: Any = None,
    ) -> list[Message]:
        """Serialize assembled AgentContext into grounded prompt messages."""
        active_builder = builder or self.context_builder
        rendered_data = redact(active_builder.render_repository_data(ctx))
        prompt_kwargs: dict[str, Any] = {"context": rendered_data, "question": question}
        rendered_history = (
            active_builder.render_history_section(ctx)
            if getattr(ctx, "recent_history", None) and hasattr(active_builder, "render_history_section")
            else ""
        )
        if isinstance(rendered_history, str) and rendered_history.strip():
            prompt_kwargs["history"] = redact(rendered_history)
        if system_instruction is not None:
            prompt_kwargs["system_instruction"] = system_instruction
        return self.prompt_builder.build_chat_prompt(**prompt_kwargs)

    def _is_real_context_builder(self, builder: Any) -> bool:
        """Return True for genuine ContextBuilder instances (skip test MagicMock doubles)."""
        return (
            isinstance(builder, ContextBuilder)
            and isinstance(getattr(builder, "overhead_tokens", None), int)
            and isinstance(getattr(builder, "_max_tokens", None), int)
        )

    def _rebuild_prepared_for_413(
        self,
        prepared: _PreparedChat,
        exc: LLMPayloadTooLargeError,
    ) -> tuple[_PreparedChat, int] | None:
        """Trim input context and/or output budget once after HTTP 413 if doing so can fit."""
        if not self._is_real_context_builder(self.context_builder):
            return None

        fixed_floor = prepared.prompt_overhead_tokens or self._estimate_chat_prompt_overhead(
            question=prepared.question,
            system_instruction=prepared.system_instruction,
            model=prepared.model,
        )
        has_trimmable_context = bool(
            prepared.chunks or prepared.history or prepared.memory or prepared.related_files
        )
        limit_tok = getattr(exc, "limit_tokens", None)
        requested_tok = getattr(exc, "requested_tokens", None)

        if limit_tok is not None:
            # If the system prompt + user question + schema alone cannot fit with 256 output tokens,
            # trimming chunks cannot rescue the request.
            if fixed_floor + 256 > limit_tok:
                return None
            new_max_output = min(self._max_output_tokens, max(256, min(1024, limit_tok - fixed_floor - 128)))
            target_total_input = max(fixed_floor, limit_tok - new_max_output - 128)
            if requested_tok is not None and requested_tok <= limit_tok:
                return None
        else:
            curr_est = max(
                fixed_floor + 256,
                int(getattr(prepared.ctx, "total_tokens", 0) or self.context_builder.max_context_tokens),
            )
            new_max_output = min(self._max_output_tokens, 1024)
            target_total_input = max(fixed_floor + 128, int(curr_est * 0.6))

        if not has_trimmable_context and new_max_output >= self._max_output_tokens:
            return None

        trimmed_ctx = self.context_builder.build(
            chunks=prepared.chunks,
            memory=prepared.memory,
            history=prepared.history,
            related_files=prepared.related_files,
            prompt_overhead_tokens=fixed_floor,
            max_tokens_override=target_total_input,
        )
        trimmed_messages = self._build_messages_for_context(
            ctx=trimmed_ctx,
            question=prepared.question,
            system_instruction=prepared.system_instruction,
        )
        updated = _PreparedChat(
            repo_uuid=prepared.repo_uuid,
            question=prepared.question,
            model=prepared.model,
            ctx=trimmed_ctx,
            messages=trimmed_messages,
            retrieval_latency_ms=prepared.retrieval_latency_ms,
            context_build_ms=prepared.context_build_ms,
            prompt_build_ms=prepared.prompt_build_ms,
            prep_latency_ms=prepared.prep_latency_ms,
            chunks_input=prepared.chunks_input,
            token_budget=trimmed_ctx.budget_tokens,
            token_utilization=(
                round(trimmed_ctx.total_tokens / trimmed_ctx.budget_tokens, 4)
                if trimmed_ctx.budget_tokens > 0
                else 0.0
            ),
            chunks=prepared.chunks,
            memory=prepared.memory,
            history=prepared.history,
            related_files=prepared.related_files,
            system_instruction=prepared.system_instruction,
            prompt_overhead_tokens=fixed_floor,
        )
        logger.warning(
            "rag_pipeline_413_retrying_with_trimmed_context",
            extra={
                "old_total_tokens": getattr(prepared.ctx, "total_tokens", 0),
                "new_total_tokens": trimmed_ctx.total_tokens,
                "new_max_output_tokens": new_max_output,
                "limit_tokens": limit_tok,
                "requested_tokens": requested_tok,
            },
        )
        return updated, new_max_output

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
                answer="Code retrieval is currently unavailable because no retriever is configured. Please verify JINA_API_KEY configuration.",
                sources=[],
                confidence="low",
                status="retrieval_degraded",
            )

        # ---- Step 1: Retrieval & Repo Metadata ---------------------------
        import asyncio

        retrieval_start = time.perf_counter()
        try:
            chunks, related_files = await asyncio.gather(
                self._retrieve(self._retrieval_query(cleaned_question, chat_history), repo_uuid),
                self._get_repository_files(repo_uuid),
            )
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
        retrieval_latency_ms = (time.perf_counter() - retrieval_start) * 1000.0

        # ---- Step 2: Shared SourceResolver fallback on explicit paths ----
        fallback_failures: list[dict[str, Any]] = []
        if not chunks and user_id is not None:
            db = self._db_session or getattr(self.grounding_validator, "_db", None)
            if not _is_mock_db_handle(db):
                candidate_paths = self._extract_candidate_file_paths(cleaned_question, related_files)
                if candidate_paths:
                    from ai.retrieval.base import CodeChunk as AICodeChunk
                    from app.services.source_resolver import SourceResolver

                    resolver = SourceResolver(db)
                    resolved_chunks: list[Any] = []
                    for cand_path in candidate_paths[:3]:
                        try:
                            res = await resolver.read(
                                repo_uuid,
                                cand_path,
                                user_id=user_id,
                                allow_github_fallback=True,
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
                            content_text = res.content or ""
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
                                    metadata={
                                        "retrieval_source": res.provenance,
                                        "total_file_lines": res.total_file_lines,
                                        "commit_sha": res.commit_sha,
                                        "ref": res.ref,
                                    },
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

        # ---- Step 3: Context assembly ------------------------------------
        t_ctx0 = time.perf_counter()
        prompt_overhead = self._estimate_chat_prompt_overhead(
            question=cleaned_question,
            system_instruction=system_instruction,
            model=selected_model,
        )
        if self._is_real_context_builder(self.context_builder):
            eff_overhead = max(self.context_builder.overhead_tokens, prompt_overhead)
            tpm_ceiling = (
                max(256, self._tpm_budget - self._max_output_tokens)
                if self._tpm_budget is not None
                else None
            )
            ctx: AgentContext = self.context_builder.build(
                chunks=chunks,
                memory=memory,
                history=chat_history,
                related_files=related_files,
                prompt_overhead_tokens=eff_overhead,
                max_tokens_override=tpm_ceiling,
            )
        else:
            eff_overhead = prompt_overhead
            ctx = self.context_builder.build(
                chunks=chunks,
                memory=memory,
                history=chat_history,
                related_files=related_files,
            )
        context_build_ms = (time.perf_counter() - t_ctx0) * 1000.0
        if isinstance(chunks, (list, tuple)) and len(chunks) > 0 and not ctx.code_chunks:
            return await self._build_no_evidence_answer(
                repo_uuid=repo_uuid,
                related_files=related_files,
                chunks_budget_exhausted=True,
            )

        # ---- Step 4: Prompt construction ---------------------------------
        t_prompt0 = time.perf_counter()
        messages = self._build_messages_for_context(
            ctx=ctx,
            question=cleaned_question,
            system_instruction=system_instruction,
        )
        prompt_build_ms = (time.perf_counter() - t_prompt0) * 1000.0
        prep_latency_ms = retrieval_latency_ms + context_build_ms + prompt_build_ms
        prep_metrics = self._build_context_metrics(
            ctx=ctx,
            chunks_input=len(chunks),
            retrieval_latency_ms=retrieval_latency_ms,
            context_build_ms=context_build_ms,
            prompt_build_ms=prompt_build_ms,
            prep_latency_ms=prep_latency_ms,
        )
        self.last_metrics = prep_metrics

        return _PreparedChat(
            repo_uuid=repo_uuid,
            question=cleaned_question,
            model=selected_model,
            ctx=ctx,
            messages=messages,
            retrieval_latency_ms=retrieval_latency_ms,
            context_build_ms=context_build_ms,
            prompt_build_ms=prompt_build_ms,
            prep_latency_ms=prep_latency_ms,
            chunks_input=len(chunks),
            token_budget=prep_metrics["token_budget"],
            token_utilization=prep_metrics["token_utilization"],
            chunks=tuple(chunks),
            memory=tuple(memory),
            history=tuple(chat_history),
            related_files=tuple(related_files),
            system_instruction=system_instruction,
            prompt_overhead_tokens=eff_overhead,
        )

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
    ) -> dict[str, Any]:
        """Compute non-sensitive context-budget and preparation latency metrics."""
        active_builder = ctx_builder or self.context_builder
        raw_budget = getattr(active_builder, "max_context_tokens", None)
        if not isinstance(raw_budget, (int, float)):
            raw_budget = getattr(active_builder, "_max_tokens", 0)
        token_budget = int(raw_budget) if isinstance(raw_budget, (int, float)) else 0
        raw_reserved = getattr(active_builder, "reserved_output_tokens", None)
        if not isinstance(raw_reserved, (int, float)):
            raw_reserved = getattr(ctx, "reserved_output_tokens", 0)
        reserved_output = int(raw_reserved) if isinstance(raw_reserved, (int, float)) else 0
        raw_eff_budget = getattr(ctx, "budget_tokens", None)
        effective_input_budget = (
            int(raw_eff_budget)
            if isinstance(raw_eff_budget, (int, float)) and raw_eff_budget > 0
            else max(0, token_budget - reserved_output)
        )
        raw_total_tokens = getattr(ctx, "total_tokens", 0)
        tokens_used = int(raw_total_tokens) if isinstance(raw_total_tokens, (int, float)) else 0
        raw_ret_metrics = getattr(self.retriever, "last_metrics", None)
        retrieval_metrics = dict(raw_ret_metrics) if isinstance(raw_ret_metrics, dict) else {}
        kept_chunks = getattr(ctx, "code_chunks", None)
        related_files = getattr(ctx, "related_files", None)
        recent_history = getattr(ctx, "recent_history", None)
        raw_chunk_t = getattr(ctx, "chunk_tokens", 0)
        raw_mem_t = getattr(ctx, "memory_tokens", 0)
        raw_hist_t = getattr(ctx, "history_tokens", 0)
        raw_dropped = getattr(ctx, "chunks_dropped_for_budget", 0)
        budget_exhausted = bool(getattr(ctx, "budget_exhausted", False))
        return {
            "chunks_input": int(chunks_input),
            "chunks_kept": len(kept_chunks) if isinstance(kept_chunks, (list, tuple)) else 0,
            "chunks_dropped_for_budget": int(raw_dropped)
            if isinstance(raw_dropped, (int, float))
            else 0,
            "budget_exhausted": budget_exhausted,
            "files_metadata_count": len(related_files)
            if isinstance(related_files, (list, tuple))
            else 0,
            "history_messages_kept": len(recent_history)
            if isinstance(recent_history, (list, tuple))
            else 0,
            "token_budget": token_budget,
            "reserved_output_tokens": reserved_output,
            "effective_input_budget": effective_input_budget,
            "tokens_used": tokens_used,
            "chunk_tokens": int(raw_chunk_t) if isinstance(raw_chunk_t, (int, float)) else 0,
            "memory_tokens": int(raw_mem_t) if isinstance(raw_mem_t, (int, float)) else 0,
            "history_tokens": int(raw_hist_t) if isinstance(raw_hist_t, (int, float)) else 0,
            "token_utilization": PipelinePerformanceTracker.compute_token_utilization(
                tokens_used, effective_input_budget or token_budget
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

    async def _ground_and_redact(
        self, raw_answer: RepositoryAnswer, prepared: "_PreparedChat"
    ) -> RepositoryAnswer:
        """Step 6: drop hallucinated citations, fail closed if unsupported, and redact secrets."""
        try:
            validated = await self.grounding_validator.validate_sources(
                raw_answer, prepared.repo_uuid, retrieved_chunks=prepared.ctx.code_chunks
            )
        except TypeError:
            validated = await self.grounding_validator.validate_sources(
                raw_answer, prepared.repo_uuid
            )
        validated = await self._apply_fail_closed_if_needed(
            raw_answer=raw_answer,
            validated=validated,
            repo_uuid=prepared.repo_uuid,
            related_files=prepared.ctx.related_files,
        )
        return validated.model_copy(
            update={"answer": redact(validated.answer), "agent_metadata": None}
        )

    def _log_completion(
        self,
        prepared: "_PreparedChat",
        raw_answer: RepositoryAnswer,
        validated: RepositoryAnswer,
        start_time: float,
        llm_latency_ms: float,
    ) -> None:
        ctx = prepared.ctx
        total_ms = (time.perf_counter() - start_time) * 1000.0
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
        r"\b(it|its|this|that|these|those|they|them|there|above|same|previous|earlier|also)\b",
        re.IGNORECASE,
    )

    @classmethod
    def _retrieval_query(cls, question: str, history: list[ChatMessage]) -> str:
        """Retrieval query for this turn: short or pronoun-led follow-ups borrow the previous user question."""
        if not history:
            return question
        previous = next(
            (m.content for m in reversed(history) if m.role == "user" and m.content.strip()), ""
        )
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
    ) -> RepositoryAnswer:
        """
        Produce a grounded final RepositoryAnswer from agent-accumulated evidence.

        Reuses ContextBuilder, PromptBuilder, JSON repair loop, GroundingValidator,
        and secret redaction to ensure that agent-generated answers strictly adhere
        to the exact same citation and grounding standards as normal chat.
        """
        start_time = time.perf_counter()
        cleaned_question = (question or "").strip()
        repo_uuid = self._coerce_uuid(repository_id)
        memory = memory or []
        chat_history = self._normalise_history(history or [])
        selected_model = model or self._model
        selected_provider = (
            provider if isinstance(provider, str) and provider.strip() else self._provider
        )

        # Guard against empty query
        if not cleaned_question:
            return RepositoryAnswer(
                answer="Please provide a valid question about the repository.",
                sources=[],
                confidence="low",
                status="invalid_output",
                agent_metadata=agent_metadata,
            )

        # Retrieve related files for repository overview context
        related_files = await self._get_repository_files(repo_uuid)

        if not evidence_chunks:
            return await self._build_no_evidence_answer(
                repo_uuid=repo_uuid,
                related_files=related_files,
                agent_metadata=agent_metadata,
            )

        normalized_evidence = [
            ch.to_code_chunk()
            if hasattr(ch, "to_code_chunk") and callable(ch.to_code_chunk)
            else ch
            for ch in evidence_chunks
        ]

        active_builder: Any = self.context_builder
        resolved_out_tokens = (
            max(1, int(max_output_tokens))
            if isinstance(max_output_tokens, int) and max_output_tokens > 0
            else self._max_output_tokens
        )
        agent_prompt_overhead = self._estimate_chat_prompt_overhead(
            question=cleaned_question,
            provider=selected_provider,
            model=selected_model,
        )
        if self._is_real_context_builder(self.context_builder) and (
            max_input_tokens is not None
            or max_output_tokens is not None
            or selected_provider != self._provider
            or (self._tpm_budget is not None and selected_provider == "groq")
        ):
            base_budget = int(self.context_builder.max_context_tokens)
            capped_budget = (
                min(base_budget, int(max_input_tokens))
                if isinstance(max_input_tokens, int) and max_input_tokens > 0
                else base_budget
            )
            if self._tpm_budget is not None and selected_provider == "groq":
                capped_budget = min(capped_budget, max(256, self._tpm_budget - resolved_out_tokens))
                safe_out_reserve = 0
            else:
                safe_out_reserve = (
                    resolved_out_tokens if capped_budget > resolved_out_tokens + 512 else 0
                )
            active_builder = ContextBuilder(
                max_context_tokens=capped_budget,
                overhead_tokens=max(self.context_builder.overhead_tokens, agent_prompt_overhead),
                provider=selected_provider,
                model=selected_model,
                safety_factor=self.context_builder._safety_factor,
                reserved_output_tokens=safe_out_reserve,
            )

        # Context assembly
        t_ctx0 = time.perf_counter()
        if self._is_real_context_builder(active_builder):
            ctx: AgentContext = active_builder.build(
                chunks=normalized_evidence,
                memory=memory,
                history=chat_history,
                related_files=related_files,
                prompt_overhead_tokens=max(active_builder.overhead_tokens, agent_prompt_overhead),
            )
        else:
            ctx = active_builder.build(
                chunks=normalized_evidence,
                memory=memory,
                history=chat_history,
                related_files=related_files,
            )
        context_build_ms = (time.perf_counter() - t_ctx0) * 1000.0
        if len(normalized_evidence) > 0 and not ctx.code_chunks:
            return await self._build_no_evidence_answer(
                repo_uuid=repo_uuid,
                related_files=related_files,
                agent_metadata=agent_metadata,
                chunks_budget_exhausted=True,
            )

        # Prompt construction (preserving bounded conversation history cleanly)
        t_prompt0 = time.perf_counter()
        rendered_data = redact(active_builder.render_repository_data(ctx))
        prompt_kwargs: dict[str, Any] = {
            "context": rendered_data,
            "question": cleaned_question,
        }
        if ctx.recent_history and hasattr(active_builder, "render_history_section"):
            rendered_history = active_builder.render_history_section(ctx)
            if isinstance(rendered_history, str) and rendered_history.strip():
                prompt_kwargs["history"] = redact(rendered_history)
        messages = self.prompt_builder.build_chat_prompt(**prompt_kwargs)
        prompt_build_ms = (time.perf_counter() - t_prompt0) * 1000.0

        # LLM call with JSON repair loop
        t_llm0 = time.perf_counter()
        raw_answer = await self._generate_with_repair(
            messages=messages,
            original_question=cleaned_question,
            model=selected_model,
            max_tokens=resolved_out_tokens,
        )
        llm_latency_ms = (time.perf_counter() - t_llm0) * 1000.0

        # Grounding validation & secret redaction
        try:
            validated = await self.grounding_validator.validate_sources(
                raw_answer, repo_uuid, retrieved_chunks=ctx.code_chunks
            )
        except TypeError:
            validated = await self.grounding_validator.validate_sources(raw_answer, repo_uuid)

        total_latency_ms = (time.perf_counter() - start_time) * 1000.0
        context_metrics = self._build_context_metrics(
            ctx=ctx,
            chunks_input=len(normalized_evidence),
            retrieval_latency_ms=0.0,
            context_build_ms=context_build_ms,
            prompt_build_ms=prompt_build_ms,
            prep_latency_ms=context_build_ms + prompt_build_ms,
            ctx_builder=active_builder,
        )
        context_metrics["llm_latency_ms"] = round(llm_latency_ms, 3)
        context_metrics["finalize_latency_ms"] = round(total_latency_ms, 3)
        self.last_metrics = context_metrics

        updated_meta: dict[str, Any] | None = (
            dict(agent_metadata) if isinstance(agent_metadata, dict) else None
        )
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
    ) -> list[Any]:
        """
        Public retrieval endpoint matching RetrievalPipeline contract.
        Supports hybrid retrieval across pgvector and lexical FTS.
        """
        repo_uuid = self._coerce_uuid(repository_id)
        if self.retriever is None:
            logger.debug("rag_pipeline_no_retriever")
            return []

        try:
            with trace.get_tracer(__name__).start_as_current_span(
                "rag.retrieve", attributes={"retrieval.top_k": top_k},
                record_exception=False, set_status_on_exception=False,
            ):
                return await self.retriever.retrieve(
                    query=query,
                    repository_id=repo_uuid,
                    top_k=top_k,
                )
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
    ) -> list[Any]:
        """Internal retrieval delegating to public retrieve()."""
        return await self.retrieve(query, repository_id, top_k=self._max_retrieval_top_k)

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
            elif base and re.search(
                rf"(?<![A-Za-z0-9_.-]){re.escape(base.lower())}(?![A-Za-z0-9_.-])", q_lower
            ):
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
            stem_ratio = (
                difflib.SequenceMatcher(None, req_stem, cand_stem).ratio()
                if req_stem and cand_stem
                else 0.0
            )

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
        if _is_mock_db_handle(db):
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
                repo_stmt = select(DBRepo.sync_status, DBRepo.last_sync_error).where(
                    DBRepo.id == repo_uuid
                )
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
                            r_res = s.execute(
                                select(DBRepo.sync_status, DBRepo.last_sync_error).where(
                                    DBRepo.id == repo_uuid
                                )
                            )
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
                state_info["sync_status"] = (
                    getattr(raw_status, "value", str(raw_status)) if raw_status else None
                )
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
            statuses = {
                str(f.get("status") or "").strip() for f in merged_failures if f.get("status")
            }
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
                msg = f"The requested file is binary and cannot be inspected as source text ({err_details})."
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
                target_label = (
                    f"'{missing_targets[0]}'" if missing_targets else "the requested file"
                )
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
                            res = (
                                await exec_fn(stmt)
                                if inspect.iscoroutinefunction(exec_fn)
                                else exec_fn(stmt)
                            )
                            scalars_fn: Any = getattr(res, "scalars", None)
                            if callable(scalars_fn):
                                rows = list(scalars_fn().all())
                            elif hasattr(res, "all"):
                                rows = list(res.all())
                    else:
                        with candidate as s:
                            exec_fn = s.execute
                            res = (
                                await exec_fn(stmt)
                                if inspect.iscoroutinefunction(exec_fn)
                                else exec_fn(stmt)
                            )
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
        prepared: _PreparedChat | None = None,
    ) -> RepositoryAnswer:
        """
        Call the LLM and apply a self-healing JSON repair loop if output is malformed.

        Attempts up to ``_max_repair_attempts`` times. On final failure, raises
        APIError(500) so the caller can return a structured error to the API consumer.

        Raises:
            APIError(413) — on unrecoverable payload-too-large errors.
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
        req = LLMRequest(
            model=target_model,
            messages=list(messages),
            max_tokens=max_tokens or self._max_output_tokens,
            response_schema=RepositoryAnswer,
        )
        trimmed_413_attempted = False

        for attempt in range(self._max_repair_attempts):
            try:
                try:
                    response = await self.llm.generate(req)
                    raw_content = getattr(response, "content", "")
                except LLMPayloadTooLargeError as payload_err:
                    if not trimmed_413_attempted and prepared is not None:
                        trimmed = self._rebuild_prepared_for_413(prepared, payload_err)
                        if trimmed is not None:
                            trimmed_413_attempted = True
                            prepared, retry_max_out = trimmed
                            req.messages = list(prepared.messages)
                            req.max_tokens = retry_max_out
                            try:
                                response = await self.llm.generate(req)
                                raw_content = getattr(response, "content", "")
                            except LLMValidationError as val_err:
                                raw_content = getattr(val_err, "raw_response", None) or str(val_err)
                        else:
                            raise
                    else:
                        raise
                except LLMValidationError as val_err:
                    raw_content = getattr(val_err, "raw_response", None) or str(val_err)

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

                    # Inject bounded, redacted repair prompt and retry (AI-11, AI-12)
                    bounded_content = redact(raw_content[:1000]) if raw_content else ""
                    logger.warning(
                        "rag_pipeline_json_repair_attempt",
                        extra={"attempt": attempt + 1, "error_type": type(parse_err).__name__},
                    )
                    req.messages.append(Message(role="assistant", content=bounded_content))
                    req.messages.append(
                        Message(
                            role="user",
                            content=(
                                f"Your previous response was invalid JSON: {type(parse_err).__name__}. "
                                "Please return ONLY a valid JSON object matching the schema. "
                                "Do not wrap it in markdown code fences."
                            ),
                        )
                    )

            except LLMTimeoutError as exc:
                raise APIError(
                    503,
                    ErrorCode.SERVICE_UNAVAILABLE,
                    "LLM provider timed out while generating the response. Please try again.",
                    retryable=True,
                ) from exc

            except LLMPayloadTooLargeError as exc:
                raise APIError(
                    413,
                    ErrorCode.PAYLOAD_TOO_LARGE,
                    "The prompt and repository context exceed the AI model token limit. Please ask a shorter question or narrow the context.",
                    retryable=False,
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
