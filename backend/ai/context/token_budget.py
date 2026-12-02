"""Token budget management, estimation, and allocation routines.
Owner: Meet — W1-12 / Issue #189 Token Budget Calibration
"""

from __future__ import annotations

import collections
from dataclasses import dataclass
from datetime import datetime, timezone
import functools
import json
import logging
import math
import os
import re
import threading
from collections.abc import Callable, Sequence
from typing import Any

try:
    import tiktoken
except ImportError:
    tiktoken = None  # type: ignore

from .models import ChatMessage

logger = logging.getLogger(__name__)

_ENCODING_NAME: str = "cl100k_base"
_OVERHEAD_TOKENS: int = 500
_BPE_WORD_PUNCT_RE = re.compile(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]+")

# Default recommended safety factor for approximate tokenizers (Issue #189)
DEFAULT_SAFETY_FACTOR: float = 1.15

# Mapping of provider names to their standard or closest approximate tiktoken encoding
PROVIDER_ENCODINGS: dict[str, str] = {
    "openai": "cl100k_base",
    "groq": "cl100k_base",
    # Gemini uses a proprietary SentencePiece tokenizer (~256k vocab).
    # Local tiktoken is retained for speed as an explicit approximation with safety factor.
    "gemini": "cl100k_base",
}

# Model-specific encoding mappings
MODEL_ENCODINGS: dict[str, str] = {
    # Modern OpenAI models
    "gpt-4o": "o200k_base",
    "gpt-4o-mini": "o200k_base",
    "o1": "o200k_base",
    "o1-preview": "o200k_base",
    "o1-mini": "o200k_base",
    "o3": "o200k_base",
    "o3-mini": "o200k_base",
    # Legacy / standard OpenAI
    "gpt-4": "cl100k_base",
    "gpt-4-turbo": "cl100k_base",
    "gpt-3.5-turbo": "cl100k_base",
    # Groq models (BPE compatible)
    "openai/gpt-oss-120b": "cl100k_base",
    "llama-3.3-70b-versatile": "cl100k_base",
    "llama-3.1-8b-instant": "cl100k_base",
    "qwen/qwen3.8-27b": "cl100k_base",
    # Gemini models (approximate cl100k_base)
    "gemini-3.8-flash": "cl100k_base",
    "gemini-3.8-flash-lite": "cl100k_base",
    "gemini-2.5-flash": "cl100k_base",
    "gemini-2.5-flash-lite": "cl100k_base",
    "gemini-3.5-flash-lite": "cl100k_base",
    "gemini-3.5-flash": "cl100k_base",
    "gemini-flash-latest": "cl100k_base",
    "gemini-flash-lite-latest": "cl100k_base",
    "gemini-1.5-flash": "cl100k_base",
    "gemini-2.0-flash": "cl100k_base",
    "gemini-1.5-pro": "cl100k_base",
}

# Provider-specific safety factors
PROVIDER_SAFETY_FACTORS: dict[str, float] = {
    "gemini": 1.15,  # ~10-20% tokenizer discrepancy margin for SentencePiece vs cl100k_base
    "groq": 1.05,    # Groq hosts Llama/gpt-oss BPE models, slight variance
    "openai": 1.0,   # Exact tokenization via tiktoken
}


def get_encoding_for_model(model: str | None = None, provider: str | None = None) -> str:
    """Return appropriate tiktoken encoding name for model or provider.

    Falls back safely to 'cl100k_base' if model/provider is unknown or unspecified.
    """
    if model:
        norm_m = model.strip()
        if norm_m in MODEL_ENCODINGS:
            return MODEL_ENCODINGS[norm_m]
        norm_lower = norm_m.lower()
        for k, v in MODEL_ENCODINGS.items():
            if k.lower() == norm_lower:
                return v
    if provider:
        norm_p = provider.strip().lower()
        if norm_p in PROVIDER_ENCODINGS:
            return PROVIDER_ENCODINGS[norm_p]
    return _ENCODING_NAME


def get_safety_factor(
    provider: str | None = None,
    custom_factor: float | None = None,
) -> float:
    """Return the effective token safety factor for the given provider or custom factor.

    Priority:
    1. custom_factor (explicit parameter override)
    2. Environment variable AI_TOKEN_SAFETY_FACTOR
    3. PROVIDER_SAFETY_FACTORS mapping for the given provider
    4. DEFAULT_SAFETY_FACTOR (1.15)
    """
    if custom_factor is not None:
        if not math.isfinite(custom_factor) or custom_factor <= 0:
            raise ValueError(f"Safety factor must be finite and positive, got {custom_factor}")
        return float(custom_factor)

    env_val = os.getenv("AI_TOKEN_SAFETY_FACTOR")
    if env_val:
        try:
            parsed = float(env_val)
            if math.isfinite(parsed) and parsed > 0:
                return parsed
            logger.warning(
                "Invalid non-positive or non-finite AI_TOKEN_SAFETY_FACTOR '%s', ignoring.",
                env_val,
            )
        except ValueError:
            logger.warning(
                "Failed to parse AI_TOKEN_SAFETY_FACTOR '%s', ignoring.",
                env_val,
            )

    if provider:
        norm_p = provider.strip().lower()
        if norm_p in PROVIDER_SAFETY_FACTORS:
            return PROVIDER_SAFETY_FACTORS[norm_p]

    return DEFAULT_SAFETY_FACTOR


def calculate_effective_budget(
    budget: int,
    safety_factor: float | None = None,
    provider: str | None = None,
) -> int:
    """Calculate the effective token budget scaled down by the safety factor margin.

    effective_budget = max(0, int(budget / safety_factor))

    Ensures that when raw tiktoken estimation is performed, the actual provider tokens
    will not exceed the configured budget.
    """
    if budget <= 0:
        return 0
    factor = get_safety_factor(provider=provider, custom_factor=safety_factor)
    return max(0, int(budget / factor))


@functools.lru_cache(maxsize=8)
def _get_encoder(encoding_name: str = _ENCODING_NAME) -> Any:
    """Return the cached tiktoken encoder (thread-safe and reusable), or None if unavailable offline."""
    if tiktoken is None:
        return None
    try:
        return tiktoken.get_encoding(encoding_name)
    except Exception as exc:
        logger.warning(
            "tiktoken_encoder_unavailable_using_fallback",
            extra={"encoding_name": encoding_name, "error": str(exc)},
        )
        return None


def get_tokenizer_mode(encoding_name: str = _ENCODING_NAME) -> str:
    """Report honestly whether counting uses tiktoken BPE or offline regex approximation."""
    return "tiktoken" if _get_encoder(encoding_name) is not None else "offline_regex_approx"


def _approximate_bpe_tokens(text: str) -> int:
    """Approximate cl100k_base token count offline when tiktoken blob cache is unreachable."""
    if not text:
        return 0
    return max(1, len(_BPE_WORD_PUNCT_RE.findall(text)))


def count_tokens(
    text: str,
    encoding_name: str = _ENCODING_NAME,
    safety_factor: float = 1.0,
) -> int:
    """
    Return the number of tokens in *text* using cl100k_base (or specified) encoding.

    Safety:
        Uses ``disallowed_special=()`` so untrusted repository code containing
        special tokens (e.g. ``<|endoftext|>``) does not raise a ValueError.

    If safety_factor is specified and != 1.0, scales raw tokens deterministically:
        ceil(raw_tokens * safety_factor)
    """
    if not text:
        return 0
    if tiktoken is None:
        raw = _approximate_bpe_tokens(text)
    else:
        try:
            enc = _get_encoder(encoding_name)
            if enc is None:
                raw = _approximate_bpe_tokens(text)
            else:
                raw = len(enc.encode(text, disallowed_special=()))
        except Exception as exc:
            logger.warning(
                "token_counting_fallback",
                extra={"error": str(exc), "text_len": len(text)},
            )
            raw = _approximate_bpe_tokens(text)

    if safety_factor != 1.0 and safety_factor > 0:
        return int(math.ceil(raw * safety_factor))
    return raw


def estimate_tokens(
    text: str,
    encoding_name: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    safety_factor: float | None = None,
) -> int:
    """
    Return estimated token count for *text*, scaled by provider-aware safety factor.

    Formula:
        ceil(raw_tokens * safety_factor)
    """
    if not text:
        return 0
    enc = encoding_name or get_encoding_for_model(model=model, provider=provider)
    factor = get_safety_factor(provider=provider, custom_factor=safety_factor)
    return count_tokens(text, encoding_name=enc, safety_factor=factor)


@dataclass(frozen=True)
class RequestTokenEstimate:
    """Detailed token estimate for a complete model request payload."""

    raw_tokens: int
    estimated_tokens: int
    safety_factor: float
    encoding_name: str
    tokenizer_mode: str
    provider: str | None = None
    model: str | None = None
    message_tokens: int = 0
    framing_tokens: int = 0
    tool_call_tokens: int = 0
    tool_result_tokens: int = 0
    tool_definition_tokens: int = 0
    schema_tokens: int = 0


def _coerce_positive_int(val: Any, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{name} must be a positive integer, got {val!r}")
    fval = float(val)
    if not math.isfinite(fval) or fval <= 0 or fval != int(fval):
        raise ValueError(f"{name} must be a finite positive integer, got {val!r}")
    return int(fval)


def compute_input_token_cap(
    *,
    app_window: int | None,
    model_window: int | None,
    output_reserve: int,
    agent_input_allowance: int | None = None,
) -> int:
    """Compute effective input token cap: min(min(W_app, W_model) - O, A)."""
    windows: list[int] = []
    if app_window is not None:
        windows.append(_coerce_positive_int(app_window, "app_window"))
    if model_window is not None:
        windows.append(_coerce_positive_int(model_window, "model_window"))
    if not windows:
        raise ValueError("At least one of app_window or model_window must be provided.")

    if isinstance(output_reserve, bool) or not isinstance(output_reserve, (int, float)):
        raise ValueError(f"output_reserve must be non-negative integer, got {output_reserve!r}")
    f_out = float(output_reserve)
    if not math.isfinite(f_out) or f_out < 0 or f_out != int(f_out):
        raise ValueError(f"output_reserve must be a non-negative integer, got {output_reserve!r}")
    reserve_int = int(f_out)

    effective_window = min(windows)
    cap = effective_window - reserve_int
    if agent_input_allowance is not None:
        if isinstance(agent_input_allowance, bool) or not isinstance(agent_input_allowance, (int, float)):
            raise ValueError(f"agent_input_allowance must be an integer, got {agent_input_allowance!r}")
        cap = min(cap, int(agent_input_allowance))
    return cap


def _serialize_accounting_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if hasattr(value, "model_dump") and callable(value.model_dump):
        value = value.model_dump(exclude_none=True)
    elif hasattr(value, "to_dict") and callable(value.to_dict):
        value = value.to_dict()
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        return str(value)


def estimate_messages_tokens(
    messages: Sequence[Any],
    provider: str | None = None,
    model: str | None = None,
    safety_factor: float | None = None,
    per_message_overhead: int = 4,
) -> int:
    """
    Estimate total input tokens for a sequence of conversation messages including per-message framing
    and any attached tool-call / tool-result metadata.
    """
    if not messages:
        return 0
    return estimate_request_tokens(
        {"messages": list(messages)},
        provider=provider,
        model=model,
        safety_factor=safety_factor,
        per_message_overhead=per_message_overhead,
    ).estimated_tokens


def estimate_request_tokens(
    request: Any,
    *,
    provider: str | None = None,
    model: str | None = None,
    safety_factor: float | None = None,
    per_message_overhead: int = 4,
) -> RequestTokenEstimate:
    """
    Estimate complete input tokens for an LLMRequest, LLMToolRequest, or provider accounting payload.

    Counts system/user/assistant/tool messages, correlation/role/name framing, assistant tool-call
    arguments, tool results, tool definitions, and structured-output schemas.
    Excludes output token reservations (e.g. max_tokens/maxOutputTokens) and applies safety_factor once.
    """
    resolved_provider = provider
    resolved_model = model

    if isinstance(request, Sequence) and not isinstance(request, (str, bytes, bytearray)):
        payload: dict[str, Any] = {"messages": list(request)}
    elif isinstance(request, dict):
        payload = request
    else:
        payload = {
            "model": getattr(request, "model", None),
            "messages": list(getattr(request, "messages", []) or []),
            "tools": getattr(request, "tools", None),
            "tool_choice": getattr(request, "tool_choice", None),
            "response_format": getattr(request, "response_format", None),
            "response_schema": getattr(request, "response_schema", None),
            "response_schema_mode": getattr(request, "response_schema_mode", None),
        }

    if not resolved_model and isinstance(payload.get("model"), str):
        resolved_model = payload.get("model")

    enc = get_encoding_for_model(model=resolved_model, provider=resolved_provider)
    factor = get_safety_factor(provider=resolved_provider, custom_factor=safety_factor)
    mode = get_tokenizer_mode(enc)

    message_tokens = 0
    framing_tokens = 0
    tool_call_tokens = 0
    tool_result_tokens = 0
    tool_definition_tokens = 0
    schema_tokens = 0

    def _raw_count(text: str) -> int:
        return count_tokens(text, encoding_name=enc, safety_factor=1.0) if text else 0

    # 1. Gemini-style system_instruction & contents payload
    sys_instr = payload.get("system_instruction")
    if isinstance(sys_instr, dict):
        parts = sys_instr.get("parts") or []
        sys_text = "\n".join(str(p.get("text", "")) for p in parts if isinstance(p, dict) and p.get("text"))
        if sys_text:
            message_tokens += _raw_count(sys_text)
            framing_tokens += per_message_overhead

    contents = payload.get("contents")
    if isinstance(contents, list):
        for entry in contents:
            if not isinstance(entry, dict):
                message_tokens += _raw_count(_serialize_accounting_value(entry))
                framing_tokens += per_message_overhead
                continue
            role = str(entry.get("role") or "")
            framing_tokens += per_message_overhead + (_raw_count(role) if role else 0)
            for part in entry.get("parts") or []:
                if not isinstance(part, dict):
                    message_tokens += _raw_count(_serialize_accounting_value(part))
                    continue
                if "text" in part and part["text"] is not None:
                    message_tokens += _raw_count(str(part["text"]))
                if "functionCall" in part:
                    tool_call_tokens += _raw_count(_serialize_accounting_value(part["functionCall"]))
                if "functionResponse" in part:
                    tool_result_tokens += _raw_count(_serialize_accounting_value(part["functionResponse"]))

    # 2. OpenAI/normalized messages list
    messages = payload.get("messages")
    if isinstance(messages, Sequence) and not isinstance(messages, (str, bytes, bytearray)):
        for msg in messages:
            if isinstance(msg, dict):
                role = str(msg.get("role") or "")
                content = msg.get("content")
                name = msg.get("name")
                tool_call_id = msg.get("tool_call_id")
                tool_calls = msg.get("tool_calls")
            else:
                role = str(getattr(msg, "role", "") or "")
                content = getattr(msg, "content", "")
                name = getattr(msg, "name", None)
                tool_call_id = getattr(msg, "tool_call_id", None)
                tool_calls = getattr(msg, "tool_calls", None)

            if isinstance(content, dict):
                content_str = _serialize_accounting_value(content)
            elif content is None:
                content_str = ""
            else:
                content_str = str(content)

            if role == "tool":
                tool_result_tokens += _raw_count(content_str)
            else:
                message_tokens += _raw_count(content_str)

            meta_extra = "".join(
                part for part in (str(name or ""), str(tool_call_id or "")) if part
            )
            framing_tokens += per_message_overhead + _raw_count(meta_extra)

            if tool_calls:
                for tc in tool_calls:
                    tool_call_tokens += _raw_count(_serialize_accounting_value(tc))

    # 3. Tool definitions & tool_choice / toolConfig
    tools = payload.get("tools")
    if tools:
        tool_list = list(tools) if isinstance(tools, Sequence) and not isinstance(tools, (str, bytes)) else [tools]
        for tool_def in tool_list:
            tool_definition_tokens += _raw_count(_serialize_accounting_value(tool_def))

    for tc_key in ("tool_choice", "toolConfig"):
        tc_val = payload.get(tc_key)
        if tc_val is not None:
            tool_definition_tokens += _raw_count(_serialize_accounting_value(tc_val))

    # 4. Structured output schemas / response_format / Gemini generationConfig schema fields
    resp_format = payload.get("response_format")
    if resp_format is not None:
        schema_tokens += _raw_count(_serialize_accounting_value(resp_format))

    resp_schema = payload.get("response_schema")
    if resp_schema is not None:
        if hasattr(resp_schema, "model_json_schema") and callable(resp_schema.model_json_schema):
            try:
                schema_dict = resp_schema.model_json_schema()
                schema_tokens += _raw_count(_serialize_accounting_value(schema_dict))
            except Exception:
                schema_tokens += _raw_count(str(resp_schema))
        else:
            schema_tokens += _raw_count(_serialize_accounting_value(resp_schema))

    gen_cfg = payload.get("generationConfig")
    if isinstance(gen_cfg, dict):
        # Count only schema/mime directives, NEVER maxOutputTokens/temperature output params
        schema_subset = {
            k: v
            for k, v in gen_cfg.items()
            if k in ("responseMimeType", "responseSchema")
        }
        if schema_subset:
            schema_tokens += _raw_count(_serialize_accounting_value(schema_subset))

    raw_tokens = (
        message_tokens
        + framing_tokens
        + tool_call_tokens
        + tool_result_tokens
        + tool_definition_tokens
        + schema_tokens
    )
    estimated = int(math.ceil(raw_tokens * factor)) if raw_tokens > 0 else 0

    return RequestTokenEstimate(
        raw_tokens=raw_tokens,
        estimated_tokens=estimated,
        safety_factor=factor,
        encoding_name=enc,
        tokenizer_mode=mode,
        provider=resolved_provider,
        model=resolved_model,
        message_tokens=message_tokens,
        framing_tokens=framing_tokens,
        tool_call_tokens=tool_call_tokens,
        tool_result_tokens=tool_result_tokens,
        tool_definition_tokens=tool_definition_tokens,
        schema_tokens=schema_tokens,
    )


def fit_history(
    history: Sequence[ChatMessage],
    budget: int,
    formatter: Callable[[ChatMessage], str],
    safety_factor: float = 1.0,
    encoding_name: str = _ENCODING_NAME,
) -> tuple[int, list[ChatMessage]]:
    """
    Fit as many history messages as possible within *budget* tokens.

    Iterates from newest to oldest so recent turns take precedence.
    Returns (total_tokens_used, kept_messages) in chronological order.
    """
    if budget <= 0:
        return 0, []

    kept: list[ChatMessage] = []
    used = 0
    for msg in reversed(history):
        tokens = count_tokens(formatter(msg), encoding_name=encoding_name, safety_factor=safety_factor)
        if used + tokens > budget:
            break
        kept.append(msg)
        used += tokens

    kept.reverse()  # Restore original chronological order
    return used, kept


def fit_items(
    items: Sequence[Any],
    budget: int,
    formatter: Callable[[Any], str],
    safety_factor: float = 1.0,
    encoding_name: str = _ENCODING_NAME,
) -> tuple[int, list[Any]]:
    """
    Generic greedy token fitter — preserves items in priority order.

    Args:
        items:         Ordered list of items (highest priority first).
        budget:        Remaining token budget.
        formatter:     Callable(item) -> str for token counting.
        safety_factor: Optional safety multiplier applied during token check.
        encoding_name: Tokenizer encoding matching the active provider/model.

    Returns:
        (tokens_used, kept_items)
    """
    if budget <= 0:
        return 0, []

    kept: list[Any] = []
    used = 0
    for item in items:
        tokens = count_tokens(formatter(item), encoding_name=encoding_name, safety_factor=safety_factor)
        if used + tokens > budget:
            # Skip this item but keep going: a single large item used to `break` the loop, so one
            # oversized top-ranked chunk could leave the prompt with no code at all even though
            # smaller, lower-ranked chunks still fit. Order of kept items is unchanged.
            logger.debug(
                "context_truncation",
                extra={"dropped_item_tokens": tokens, "remaining_budget": budget - used},
            )
            continue
        kept.append(item)
        used += tokens
    return used, kept


# ---------------------------------------------------------------------------
# Calibration Telemetry & Ratio Calculation (Issue #189 Phase 3 & 4)
# ---------------------------------------------------------------------------


def calculate_calibration_ratio(
    estimated_tokens: int | None,
    actual_input_tokens: int | None,
) -> float | None:
    """
    Calculate estimated-to-actual ratio: estimated_tokens / actual_input_tokens.

    Direction:
        ratio > 1.0: estimate was conservative / higher than actual usage.
        ratio < 1.0: estimate was under-counting / lower than actual usage.
        ratio == 1.0: exact match.

    Returns:
        float ratio rounded to 4 decimal places, or None if:
        - either value is missing / None / not a number
        - actual_input_tokens <= 0 (safeguard against division by zero)
        - estimated_tokens < 0
    """
    if estimated_tokens is None or actual_input_tokens is None:
        return None
    try:
        est = float(estimated_tokens)
        act = float(actual_input_tokens)
        if act <= 0 or est < 0:
            return None
        return round(est / act, 4)
    except (ValueError, TypeError, ZeroDivisionError):
        return None


@dataclass(frozen=True)
class TokenCalibrationSample:
    """Record of a single prompt token calibration measurement."""

    provider: str
    model: str
    estimated_tokens: int
    actual_input_tokens: int | None
    ratio: float | None
    timestamp: str
    feature: str | None = None


class TokenCalibrationTracker:
    """In-memory thread-safe observational calibration tracker and logger."""

    def __init__(self, max_samples: int = 1000) -> None:
        self._max_samples = max_samples
        self._samples: collections.deque[TokenCalibrationSample] = collections.deque(maxlen=max_samples)
        self._lock = threading.Lock()

    def record_sample(
        self,
        provider: str,
        model: str,
        estimated_tokens: int | None,
        actual_input_tokens: int | None,
        feature: str | None = None,
        timestamp: str | None = None,
    ) -> TokenCalibrationSample | None:
        """
        Record an observational calibration sample and emit structured telemetry.

        Guaranteed never to raise an exception or break calling pipelines.
        Never logs prompt contents, source code, credentials, or keys.
        """
        try:
            ts = timestamp or datetime.now(timezone.utc).isoformat()
            ratio = calculate_calibration_ratio(estimated_tokens, actual_input_tokens)
            sample = TokenCalibrationSample(
                provider=str(provider or "unknown"),
                model=str(model or "unknown"),
                estimated_tokens=int(estimated_tokens) if estimated_tokens is not None else 0,
                actual_input_tokens=int(actual_input_tokens) if actual_input_tokens is not None else None,
                ratio=ratio,
                timestamp=ts,
                feature=feature,
            )
            with self._lock:
                self._samples.append(sample)

            # Emit structured telemetry log without sensitive prompt content
            logger.info(
                "token_budget_calibration",
                extra={
                    "provider": sample.provider,
                    "model": sample.model,
                    "estimated_tokens": sample.estimated_tokens,
                    "actual_input_tokens": sample.actual_input_tokens,
                    "estimated_to_actual_ratio": sample.ratio,
                    "timestamp": sample.timestamp,
                    "feature": sample.feature,
                },
            )
            return sample
        except Exception as exc:
            logger.warning("token_calibration_telemetry_error", extra={"error": str(exc)})
            return None

    def get_samples(
        self,
        provider: str | None = None,
        model: str | None = None,
    ) -> list[TokenCalibrationSample]:
        """Retrieve recorded calibration samples, optionally filtered by provider/model."""
        with self._lock:
            items = list(self._samples)
        if provider:
            norm_p = provider.strip().lower()
            items = [s for s in items if s.provider.lower() == norm_p]
        if model:
            norm_m = model.strip().lower()
            items = [s for s in items if s.model.lower() == norm_m]
        return items

    def get_summary(
        self,
        provider: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Return aggregate calibration telemetry summary."""
        samples = self.get_samples(provider=provider, model=model)
        valid_ratios = [s.ratio for s in samples if s.ratio is not None]
        avg_ratio = round(sum(valid_ratios) / len(valid_ratios), 4) if valid_ratios else None
        return {
            "total_samples": len(samples),
            "valid_ratio_samples": len(valid_ratios),
            "average_ratio": avg_ratio,
            "min_ratio": min(valid_ratios) if valid_ratios else None,
            "max_ratio": max(valid_ratios) if valid_ratios else None,
        }

    def clear(self) -> None:
        """Clear stored calibration samples."""
        with self._lock:
            self._samples.clear()


_GLOBAL_CALIBRATION_TRACKER = TokenCalibrationTracker()


def get_calibration_tracker() -> TokenCalibrationTracker:
    """Return the process-wide TokenCalibrationTracker singleton."""
    return _GLOBAL_CALIBRATION_TRACKER
