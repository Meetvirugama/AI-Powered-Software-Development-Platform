"""
Abstract LLM Provider Interface.

Defines the contract for all underlying LLM provider SDK adapters (Gemini, Groq,
etc.). Concrete providers encapsulate network transport, provider-specific
parameter mapping, and transient retries. High-level routing, telemetry, and structured
output validation are governed by LLMGateway.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any, Self

from .schemas import LLMRequest, LLMResponse, LLMResponseChunk, LLMToolRequest, LLMToolResponse

if TYPE_CHECKING:
    from pydantic import BaseModel


class LLMProvider(ABC):
    """
    Abstract base class for all LLM inference adapters.

    Guarantees:
    - Encapsulates exact provider SDK or HTTP wire protocol.
    - Emits strongly-typed ``LLMResponse`` instances.
    - Translates vendor-specific errors into standardized ``LLMError`` subclasses.
    """

    @abstractmethod
    async def generate(self, request: LLMRequest) -> LLMResponse:
        """
        Execute chat completion for the given structured request.

        Args:
            request: Fully constructed and validated LLMRequest.

        Returns:
            LLMResponse containing generated text, model metadata, and usage tokens.

        Raises:
            LLMTimeoutError: If the provider call exceeds the configured deadline.
            LLMRateLimitError: If provider rate limits are exhausted.
            LLMUnavailableError: If provider returns 5xx errors or connection drops.
            LLMAuthenticationError: If API credentials are rejected.
            LLMValidationError: If structured schema output fails validation.
        """
        ...

    async def generate_stream(
        self, request: LLMRequest
    ) -> AsyncIterator[LLMResponseChunk]:
        """
        Execute streaming chat completion, yielding LLMResponseChunk tokens as they arrive.

        Default base implementation collects completion and yields it as a single chunk.
        Concrete providers implement true SSE streaming.
        """
        resp = await self.generate(request)
        yield LLMResponseChunk(
            delta=resp.content,
            index=0,
            finish_reason=resp.finish_reason or "stop",
            tool_calls=resp.tool_calls,
            model=resp.model,
            provider=self.provider_name,
            input_tokens=resp.input_tokens,
            output_tokens=resp.output_tokens,
        )

    async def generate_with_tools(self, request: LLMToolRequest) -> LLMToolResponse:
        """
        Execute chat completion with tool calling support.

        Delegates to unified generate() using the normalized LLMRequest interface.
        """
        from .schemas import LLMRequest

        llm_req = LLMRequest.create(
            model=request.model,
            messages=request.messages,
            tools=request.tools,
            tool_choice=request.tool_choice,
            temperature=request.temperature,
            max_tokens=request.max_tokens,
            allow_fallback=request.allow_fallback,
            request_id=request.request_id,
            estimated_tokens=request.estimated_tokens,
            feature=request.feature,
            input_token_cap=getattr(request, "input_token_cap", None),
            context_window_tokens=getattr(request, "context_window_tokens", None),
        )
        resp = await self.generate(llm_req)
        return LLMToolResponse(
            content=resp.content,
            tool_calls=resp.tool_calls or [],
            model=resp.model,
            input_tokens=resp.input_tokens,
            output_tokens=resp.output_tokens,
            latency_ms=resp.latency_ms,
            finish_reason=resp.finish_reason,
            provider=self.provider_name,
        )

    def build_token_accounting_payload(
        self, request: LLMRequest | LLMToolRequest
    ) -> tuple[dict[str, Any], str]:
        """Build a pure normalized payload dict and resolved model name for token estimation.

        Does not execute network I/O and excludes output reservations and credentials.
        """
        effective_model = (getattr(request, "model", None) or "").strip()
        if not effective_model or effective_model == "default":
            effective_model = self.default_model
        payload: dict[str, Any] = {
            "model": effective_model,
            "messages": [m.to_dict() if hasattr(m, "to_dict") else dict(m) for m in request.messages],
        }
        tools = getattr(request, "tools", None)
        if tools:
            payload["tools"] = [
                t.to_openai_dict() if hasattr(t, "to_openai_dict") else dict(t)
                for t in tools
            ]
        tool_choice = getattr(request, "tool_choice", None)
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
        resp_format = getattr(request, "response_format", None)
        if resp_format is not None:
            payload["response_format"] = resp_format
        resp_schema = getattr(request, "response_schema", None)
        if resp_schema is not None:
            payload["response_schema"] = resp_schema
        return payload, effective_model

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Canonical identifier for the provider (e.g. 'gemini', 'groq')."""
        ...

    @property
    def default_model(self) -> str:
        """Recommended or default model name for this provider."""
        return "default"

    def _validate_structured_output(self, content: str, schema: type[BaseModel]) -> None:
        """Validate response JSON content against expected schema."""
        from .schemas import validate_structured_payload

        validate_structured_payload(content, schema, provider=self.provider_name)

    async def aclose(self) -> None:
        """Release underlying HTTP client sessions and connection pools."""

    async def __aenter__(self: Self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        await self.aclose()


__all__ = ["LLMProvider"]
