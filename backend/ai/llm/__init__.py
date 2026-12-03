"""
LLM Subsystem — Gateway, Providers, and Domain Schemas.

Single entry point for all language model inference across the platform.
"""

from .client import LLMGateway
from .groq_provider import GroqProvider
from .provider import LLMProvider
from .schemas import (
    LLMAuthenticationError,
    LLMError,
    LLMPayloadTooLargeError,
    LLMRateLimitError,
    LLMRequest,
    LLMResponse,
    LLMResponseChunk,
    LLMTimeoutError,
    LLMToolCall,
    LLMToolDefinition,
    LLMToolRequest,
    LLMToolResponse,
    LLMToolResult,
    LLMUnavailableError,
    LLMValidationError,
    Message,
    ToolParameterSchema,
    extract_json_payload,
    validate_structured_payload,
)

__all__ = [
    "GroqProvider",
    "LLMAuthenticationError",
    "LLMError",
    "LLMGateway",
    "LLMPayloadTooLargeError",
    "LLMProvider",
    "LLMRateLimitError",
    "LLMRequest",
    "LLMResponse",
    "LLMResponseChunk",
    "LLMTimeoutError",
    "LLMToolCall",
    "LLMToolDefinition",
    "LLMToolRequest",
    "LLMToolResponse",
    "LLMToolResult",
    "LLMUnavailableError",
    "LLMValidationError",
    "Message",
    "ToolParameterSchema",
    "extract_json_payload",
    "validate_structured_payload",
]
