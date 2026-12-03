"""
Groq LLM Provider — OpenAI-Compatible Low-Latency Inference with Key Rotation & Strict JSON Schemas.

Features:
    - Wraps Groq's high-speed inference endpoint using an OpenAI-compatible wire schema.
    - Automatic round-robin key rotation across API keys on rate limits.
    - Direct support for verified Groq models (`openai/gpt-oss-120b`, `openai/gpt-oss-20b`,
      `llama-3.3-70b-versatile`, `llama-3.1-8b-instant`) without silent cross-vendor remaps.
    - Strict Structured Output (`json_schema` with `strict: True` and recursive `additionalProperties: False`)
      at the provider level, with graceful fallback when constrained schema decoding fails.
    - Streaming SSE support omitting `response_format` when streaming.
    - Redacted error/log messages and safe HTTP client lifecycle management.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import math
import os
import re
import time
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from pydantic import BaseModel

from ai.key_pool import RedisAPIKeyPool, key_id_for, parse_retry_after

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
    LLMToolRequest,
    LLMToolResponse,
    LLMUnavailableError,
    LLMValidationError,
    validate_structured_payload,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants & Verified Active Groq Models
# ---------------------------------------------------------------------------

_DEFAULT_TIMEOUT_SECONDS: float = 30.0
_MAX_RETRIES: int = 3
_BACKOFF_BASE_SECONDS: float = 1.0
_GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"
_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})

_DEFAULT_MODEL = "openai/gpt-oss-120b"

_SUPPORTED_GROQ_MODELS: frozenset[str] = frozenset(
    {
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "llama-3.3-70b-versatile",
        "llama-3.1-8b-instant",
    }
)

_PROHIBITED_MODEL_PREFIXES: tuple[str, ...] = (
    "gemini",
    "models/gemini",
    "gpt-3.5",
    "gpt-4",
    "o1-",
    "o3-",
    "claude-",
)

_BEARER_PATTERN = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9_\-\.=+/]+")
_GSK_PATTERN = re.compile(r"\bgsk_[A-Za-z0-9_\-]{8,}\b")


def _redact_key(
    text: str,
    keys: Sequence[str] = (),
    extra_key: str | None = None,
) -> str:
    """Scrub all Groq API keys and Bearer credentials from error/log text."""
    if not text:
        return text
    out = text
    for key in keys:
        if key:
            out = out.replace(key, "[REDACTED]")
    if extra_key:
        out = out.replace(extra_key, "[REDACTED]")
    out = _BEARER_PATTERN.sub(r"\1[REDACTED]", out)
    out = _GSK_PATTERN.sub("[REDACTED]", out)
    return out


def _mask_key(api_key: str) -> str:
    if not api_key:
        return "none"
    if len(api_key) <= 8:
        return "***"
    return f"{api_key[:4]}...{api_key[-4:]}"


def _parse_retry_after(headers: Any) -> float | None:
    """Parse numeric seconds or HTTP-date Retry-After headers safely."""
    if headers is None or not hasattr(headers, "get"):
        return None
    ra_hdr = headers.get("Retry-After")
    if ra_hdr is None:
        ra_hdr = headers.get("retry-after")
    if not isinstance(ra_hdr, (str, int, float)) or isinstance(ra_hdr, bool):
        return None
    if isinstance(ra_hdr, (int, float)):
        val = float(ra_hdr)
        return val if math.isfinite(val) and val > 0 else None
    cleaned = ra_hdr.strip()
    if not cleaned:
        return None
    try:
        val = float(cleaned)
        return val if math.isfinite(val) and val > 0 else None
    except (ValueError, TypeError):
        pass
    try:
        dt = parsedate_to_datetime(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        delta = (dt - datetime.now(UTC)).total_seconds()
        return delta if math.isfinite(delta) and delta > 0 else None
    except (ValueError, TypeError, OverflowError):
        return None


def _is_prohibited_model(model: str) -> bool:
    lowered = model.strip().lower()
    return lowered.startswith(_PROHIBITED_MODEL_PREFIXES)


def _has_freeform_object(node: Any) -> bool:
    """Return True if a JSON schema contains freeform dicts incompatible with Groq strict=True."""
    if isinstance(node, dict):
        add_props = node.get("additionalProperties")
        if add_props is not None and add_props is not False:
            return True
        if node.get("type") == "object" and not isinstance(node.get("properties"), dict):
            return True
        return any(_has_freeform_object(v) for v in node.values())
    if isinstance(node, list):
        return any(_has_freeform_object(item) for item in node)
    return False


_UNSUPPORTED_STRICT_SCHEMA_KEYS = frozenset(
    {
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
)
_MIN_VIABLE_RETRY_OUTPUT_TOKENS = 256


def _parse_413_token_bounds(body: str) -> tuple[int | None, int | None]:
    """Extract (limit_tokens, requested_tokens) from a Groq HTTP 413 message if present."""
    match = re.search(r"Limit\s+(\d+)\s*,\s*Requested\s+(\d+)", body or "", re.IGNORECASE)
    if not match:
        return None, None
    return int(match.group(1)), int(match.group(2))


def _enforce_strict_json_schema_node(node: Any) -> Any:
    """Recursively enforce Groq strict json_schema rules and strip unsupported constraint keywords."""
    if isinstance(node, dict):
        if "$ref" in node:
            return {"$ref": node["$ref"]}
        out = {
            k: _enforce_strict_json_schema_node(v)
            for k, v in node.items()
            if k not in _UNSUPPORTED_STRICT_SCHEMA_KEYS
        }
        if isinstance(out.get("anyOf"), list):
            variants: list[Any] = []
            for variant in out["anyOf"]:
                if variant not in variants:
                    variants.append(variant)
            string_variants = [v for v in variants if isinstance(v, dict) and v.get("type") == "string"]
            null_variants = [v for v in variants if isinstance(v, dict) and v.get("type") == "null"]
            has_plain_string = any(v == {"type": "string"} for v in string_variants)
            if has_plain_string and len(string_variants) + len(null_variants) == len(variants):
                enum_hints = [
                    str(item)
                    for v in string_variants
                    for item in (v.get("enum") or [])
                ]
                if enum_hints:
                    existing_desc = str(out.get("description") or "").strip()
                    hint_suffix = f"Suggested values: {', '.join(enum_hints)}."
                    if hint_suffix not in existing_desc:
                        out["description"] = (
                            f"{existing_desc} {hint_suffix}".strip() if existing_desc else hint_suffix
                        )
                if null_variants:
                    out["anyOf"] = [{"type": "string"}, {"type": "null"}]
                else:
                    out.pop("anyOf", None)
                    out["type"] = "string"
            elif len(variants) == 1 and isinstance(variants[0], dict):
                only_variant = variants[0]
                out.pop("anyOf", None)
                for vk, vv in only_variant.items():
                    out.setdefault(vk, vv)
            else:
                out["anyOf"] = variants
        if out.get("type") == "object" or "properties" in out:
            out["type"] = "object"
            props = out.get("properties")
            out["additionalProperties"] = False
            if isinstance(props, dict):
                out["required"] = list(props.keys())
        return out
    if isinstance(node, list):
        return [_enforce_strict_json_schema_node(item) for item in node]
    return node


def build_strict_groq_json_schema(schema_cls: type[BaseModel]) -> dict[str, Any]:
    """Build a Groq provider-level `response_format` payload with `type: 'json_schema'`.

    Uses `strict: True` with recursive `additionalProperties: False` and complete `required`
    lists whenever all objects in the schema are statically shaped; drops to best-effort
    `strict: False` when the schema contains freeform `dict[str, ...]` fields that Groq's
    strict constrained decoder rejects with HTTP 400.
    """
    raw_schema = copy.deepcopy(schema_cls.model_json_schema())
    if _has_freeform_object(raw_schema):
        return {
            "type": "json_schema",
            "json_schema": {
                "name": schema_cls.__name__,
                "strict": False,
                "schema": raw_schema,
            },
        }
    strict_schema = _enforce_strict_json_schema_node(raw_schema)
    return {
        "type": "json_schema",
        "json_schema": {
            "name": schema_cls.__name__,
            "strict": True,
            "schema": strict_schema,
        },
    }


class GroqProvider(LLMProvider):
    """Concrete LLMProvider for Groq Cloud."""

    def __init__(
        self,
        api_keys: list[str] | None = None,
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
        model: str = _DEFAULT_MODEL,
        client: httpx.AsyncClient | None = None,
        concurrency_limit: int = 50,
        *,
        api_key: str | None = None,
        max_retries: int = _MAX_RETRIES,
        redis: Any = None,
        key_pool: RedisAPIKeyPool | None = None,
        tpm_budget: int | None = None,
    ) -> None:
        raw_keys: list[str] = []
        if api_keys:
            raw_keys.extend(k.strip() for k in api_keys if k and k.strip())
        if api_key and api_key.strip():
            raw_keys.append(api_key.strip())
        if not raw_keys:
            keys_str = os.getenv("GROQ_API_KEYS", "") or os.getenv("GROQ_API_KEY", "")
            raw_keys.extend(k.strip() for k in keys_str.split(",") if k.strip())

        self._api_keys = list(dict.fromkeys(raw_keys))
        if not self._api_keys:
            raise ValueError(
                "No Groq API keys configured. Set GROQ_API_KEY or GROQ_API_KEYS env var."
            )

        cleaned_model = (model or "").strip()
        if not cleaned_model or cleaned_model.lower() == "default":
            self._default_model = _DEFAULT_MODEL
        elif _is_prohibited_model(cleaned_model):
            raise ValueError(f"Unsupported non-Groq model '{model}'. Only Groq models are allowed.")
        else:
            self._default_model = cleaned_model

        self._max_retries = max_retries
        self._key_pool = key_pool or RedisAPIKeyPool(
            provider="groq",
            api_keys=self._api_keys,
            redis=redis,
        )
        self._timeout = float(timeout)
        self._external_client = client
        self._client: httpx.AsyncClient | None = None
        self._semaphore = asyncio.Semaphore(concurrency_limit)
        self._tpm_budget = (
            int(tpm_budget) if tpm_budget is not None and int(tpm_budget) > 0 else None
        )

    @property
    def provider_name(self) -> str:
        return "groq"

    @property
    def default_model(self) -> str:
        return self._default_model

    @property
    def timeout(self) -> float:
        return self._timeout

    def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout, connect=10.0),
                limits=httpx.Limits(max_keepalive_connections=20, max_connections=50),
            )
        return self._client

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def _apply_tpm_budget_clamp(self, payload: dict[str, Any], resolved_model: str) -> None:
        """Clamp max_tokens before sending when optional tpm_budget is configured."""
        if self._tpm_budget is None:
            return
        from ai.context.token_budget import (
            estimate_schema_tokens,
            estimate_tools_tokens,
            estimate_tokens,
        )

        msg_tokens = sum(
            estimate_tokens(
                str(m.get("content", "") or ""),
                provider="groq",
                model=resolved_model,
            )
            for m in payload.get("messages", [])
        )
        schema_tokens = estimate_schema_tokens(
            payload.get("response_format"),
            provider="groq",
            model=resolved_model,
        )
        tools_tokens = estimate_tools_tokens(
            payload.get("tools"),
            provider="groq",
            model=resolved_model,
        )
        estimated_prompt_tokens = msg_tokens + schema_tokens + tools_tokens
        current_max = payload.get("max_tokens", 3200)
        if estimated_prompt_tokens + current_max > self._tpm_budget:
            min_floor = 1800 if current_max > 1800 else _MIN_VIABLE_RETRY_OUTPUT_TOKENS
            safe_max = max(min_floor, self._tpm_budget - estimated_prompt_tokens)
            if safe_max < current_max:
                logger.info(
                    "groq_calibrating_max_tokens_for_tpm",
                    extra={
                        "old_max": current_max,
                        "new_max": safe_max,
                        "prompt_est": estimated_prompt_tokens,
                        "tpm_budget": self._tpm_budget,
                    },
                )
                payload["max_tokens"] = safe_max

    async def generate(self, request: LLMRequest) -> LLMResponse:
        """Execute chat completion on Groq with key rotation, strict json_schema, and backoff."""
        resolved_model = self._resolve_model(request.model)
        payload = self._build_payload(request, resolved_model, is_stream=False)

        # Optional TPM clamping for constrained free-tier deployments (opt-in via tpm_budget).
        self._apply_tpm_budget_clamp(payload, resolved_model)

        last_error: LLMError | None = None
        max_attempts = self._key_pool.max_attempts(self._max_retries)
        tried_keys: set[str] = set()
        attempt = 0
        payload_adjustments = 0

        async with self._semaphore:
            while attempt < max_attempts:
                attempt += 1
                api_key = await self._key_pool.acquire(exclude=tried_keys)
                tried_keys.add(api_key)
                client = self._get_client()

                try:
                    start_ns = time.monotonic_ns()
                    resp = await client.post(
                        _GROQ_CHAT_URL,
                        headers={
                            "Authorization": f"Bearer {api_key}",
                            "Content-Type": "application/json",
                        },
                        json=payload,
                    )
                    latency_ms = (time.monotonic_ns() - start_ns) / 1_000_000

                    if resp.status_code == 200:
                        return self._parse_response(
                            resp.json(),
                            latency_ms=latency_ms,
                            model=resolved_model,
                            schema=request.response_schema,
                        )

                    if resp.status_code == 400:
                        raw_text_full = resp.text or ""
                        err_body = _redact_key(raw_text_full[:200], self._api_keys, api_key)
                        err_inspect = _redact_key(raw_text_full[:1000], self._api_keys, api_key)
                        try:
                            err_data = resp.json()
                            if isinstance(err_data, dict):
                                err_obj = err_data.get("error", {}) or {}
                                raw_msg = err_obj.get("message", err_body)
                                err_code = err_obj.get("code", "")
                                err_body = _redact_key(str(raw_msg), self._api_keys, api_key)
                                err_inspect = f"{err_code} {err_body} {err_inspect}"
                        except (json.JSONDecodeError, ValueError, TypeError):
                            logger.debug("groq_400_raw_body_fallback")

                        # Degrade constrained response_format gracefully: json_schema -> json_object -> plain
                        err_lower = err_inspect.lower()
                        is_format_error = any(
                            kw in err_lower
                            for kw in (
                                "json",
                                "schema",
                                "response_format",
                                "strict",
                                "grammar",
                                "minlength",
                                "maxlength",
                                "minimum",
                                "maximum",
                                "additionalproperties",
                                "failed to validate",
                                "failed_generation",
                                "unsupported",
                            )
                        )
                        if is_format_error and "response_format" in payload and payload_adjustments < 4:
                            cur_rf = payload.get("response_format")
                            if isinstance(cur_rf, dict) and cur_rf.get("type") == "json_schema":
                                logger.info("groq_degrading_json_schema_to_json_object")
                                payload["response_format"] = {"type": "json_object"}
                            else:
                                logger.info("groq_retrying_without_response_format_constraint")
                                payload.pop("response_format", None)
                            payload_adjustments += 1
                            attempt = max(0, attempt - 1)
                            tried_keys.discard(api_key)
                            continue
                        raise LLMUnavailableError(
                            f"Groq 400 Bad Request: {err_body}",
                            status_code=400,
                            provider=self.provider_name,
                        )

                    if resp.status_code == 413:
                        raw_413 = resp.text
                        limit_tok, requested_tok = _parse_413_token_bounds(raw_413)
                        if payload_adjustments < 4 and self._compact_payload_for_413(
                            payload,
                            limit_tokens=limit_tok,
                            requested_tokens=requested_tok,
                        ):
                            payload_adjustments += 1
                            attempt = max(0, attempt - 1)
                            tried_keys.discard(api_key)
                            continue
                        safe_413 = _redact_key(raw_413[:250], self._api_keys, api_key)
                        raise LLMPayloadTooLargeError(
                            f"Groq payload too large (HTTP 413): {safe_413}",
                            provider=self.provider_name,
                            requested_tokens=requested_tok,
                            limit_tokens=limit_tok,
                        )

                    if resp.status_code == 404:
                        if resolved_model != _DEFAULT_MODEL and payload_adjustments < 3:
                            logger.warning(
                                "groq_model_not_found_retrying_default",
                                extra={"model": resolved_model, "default": _DEFAULT_MODEL},
                            )
                            resolved_model = _DEFAULT_MODEL
                            payload["model"] = _DEFAULT_MODEL
                            payload_adjustments += 1
                            attempt = max(0, attempt - 1)
                            tried_keys.discard(api_key)
                            continue
                        safe_404 = _redact_key(resp.text[:200], self._api_keys, api_key)
                        raise LLMUnavailableError(
                            f"Groq model '{resolved_model}' not found (HTTP 404): {safe_404}",
                            status_code=404,
                            provider=self.provider_name,
                        )

                    if resp.status_code in (401, 403):
                        await self._key_pool.mark_invalid(api_key)
                        last_error = LLMAuthenticationError(
                            f"Groq authentication failure (HTTP {resp.status_code}).",
                            status_code=resp.status_code,
                            provider=self.provider_name,
                        )
                        if attempt < max_attempts and self._key_pool.has_untried_healthy_key(tried_keys):
                            continue
                        raise last_error

                    if resp.status_code == 429:
                        retry_after = _parse_retry_after(getattr(resp, "headers", None))
                        last_error = LLMRateLimitError(
                            "Groq rate limit exceeded.",
                            retry_after=retry_after,
                            provider=self.provider_name,
                        )
                        logger.warning(
                            "groq_rate_limit_rotating_key",
                            extra={"attempt": attempt, "key_id": key_id_for(api_key)},
                        )
                        explicit_retry = parse_retry_after(getattr(resp, "headers", None), default=0.0)
                        cooldown = retry_after if retry_after is not None else (explicit_retry if explicit_retry > 0 else 60.0)
                        await self._key_pool.mark_rate_limited(api_key, cooldown_seconds=cooldown)
                        if self._key_pool.has_untried_healthy_key(tried_keys):
                            continue
                        if attempt < max_attempts:
                            sleep_time = cooldown if (retry_after is not None or explicit_retry > 0) else (2.0 * attempt)
                            await asyncio.sleep(min(sleep_time, 5.0))
                        continue

                    if resp.status_code in _RETRYABLE_STATUS_CODES:
                        last_error = LLMUnavailableError(
                            f"Groq server error (HTTP {resp.status_code}).",
                            status_code=resp.status_code,
                            provider=self.provider_name,
                        )

                except httpx.TimeoutException as exc:
                    last_error = LLMTimeoutError(
                        _redact_key(str(exc), self._api_keys, api_key),
                        provider=self.provider_name,
                    )
                except httpx.RequestError as exc:
                    last_error = LLMUnavailableError(
                        _redact_key(str(exc), self._api_keys, api_key),
                        provider=self.provider_name,
                    )

                if attempt < max_attempts:
                    wait_time = _BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
                    logger.info(
                        "groq_retry_backoff",
                        extra={
                            "attempt": attempt,
                            "wait_seconds": wait_time,
                            "error": _redact_key(str(last_error), self._api_keys, api_key),
                        },
                    )
                    await asyncio.sleep(wait_time)

        if last_error is not None:
            raise last_error

        raise LLMUnavailableError(
            f"Groq unavailable after {max_attempts} attempts.",
            provider=self.provider_name,
        )

    async def aclose(self) -> None:
        """Close internally managed HTTP client (never close caller-supplied shared clients)."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------
    # Private Helpers
    # ------------------------------------------------------------------

    def _next_key(self) -> str:
        return self._key_pool.acquire_sync()

    @staticmethod
    def _compact_payload_for_413(
        payload: dict[str, Any],
        *,
        limit_tokens: int | None = None,
        requested_tokens: int | None = None,
    ) -> bool:
        """Intelligently shrink payload size / max_tokens after HTTP 413 when doing so can fit."""
        curr_max = int(payload.get("max_tokens") or 3200)

        # When Groq provides exact (Limit, Requested) bounds, avoid futile retries if input alone
        # already meets/exceeds the TPM limit unless a schema downgrade or prompt compaction applies.
        if limit_tokens is not None and requested_tokens is not None:
            estimated_input = max(0, requested_tokens - curr_max)
            candidate = limit_tokens - estimated_input - 32
            if _MIN_VIABLE_RETRY_OUTPUT_TOKENS <= candidate < curr_max:
                new_max = min(1800, candidate)
                logger.warning(
                    "groq_413_payload_too_large_reducing_max_tokens",
                    extra={
                        "old_max_tokens": curr_max,
                        "new_max_tokens": new_max,
                        "limit_tokens": limit_tokens,
                        "requested_tokens": requested_tokens,
                    },
                )
                payload["max_tokens"] = new_max
                return True
        else:
            if curr_max > 1800:
                logger.warning(
                    "groq_413_payload_too_large_reducing_max_tokens",
                    extra={"old_max_tokens": curr_max, "new_max_tokens": 1800},
                )
                payload["max_tokens"] = 1800
                return True

        cur_rf = payload.get("response_format")
        if isinstance(cur_rf, dict) and cur_rf.get("type") == "json_schema":
            logger.warning("groq_413_downgrading_json_schema_to_json_object")
            payload["response_format"] = {"type": "json_object"}
            if curr_max > 1200 and requested_tokens is None:
                payload["max_tokens"] = 1200
            return True

        if requested_tokens is None and curr_max > 1024:
            logger.warning(
                "groq_413_payload_too_large_reducing_max_tokens",
                extra={"old_max_tokens": curr_max, "new_max_tokens": 1024},
            )
            payload["max_tokens"] = 1024
            return True

        msgs = payload.get("messages")
        if isinstance(msgs, list):
            longest_idx = -1
            longest_len = 0
            for idx, msg in enumerate(msgs):
                if isinstance(msg, dict) and msg.get("role") != "system":
                    c = msg.get("content")
                    if isinstance(c, str) and len(c) > longest_len:
                        longest_len = len(c)
                        longest_idx = idx
            if longest_idx >= 0 and longest_len > 4000:
                raw = msgs[longest_idx]["content"]
                target_len = max(3000, int(longest_len * 0.55))
                head_len = int(target_len * 0.65)
                tail_len = target_len - head_len
                msgs[longest_idx]["content"] = (
                    raw[:head_len]
                    + "\n\n[... middle content omitted to fit Groq payload limit ...]\n\n"
                    + raw[-tail_len:]
                )
                logger.warning(
                    "groq_413_compacted_user_prompt",
                    extra={"old_chars": longest_len, "new_chars": len(msgs[longest_idx]["content"])},
                )
                return True
        return False

    def _resolve_model(self, requested: str) -> str:
        cleaned = (requested or "").strip()
        if not cleaned or cleaned.lower() == "default":
            return self._default_model
        if _is_prohibited_model(cleaned):
            raise LLMValidationError(
                f"Unsupported non-Groq model '{requested}'. Only Groq models are allowed.",
                provider=self.provider_name,
            )
        if cleaned in _SUPPORTED_GROQ_MODELS or cleaned == self._default_model:
            return cleaned
        return self._default_model

    def _build_payload(
        self,
        request: LLMRequest,
        model: str,
        *,
        is_stream: bool = False,
    ) -> dict[str, Any]:
        """Convert LLMRequest into OpenAI/Groq wire format with tools and strict json_schema support."""
        messages: list[dict[str, Any]] = []
        for m in request.messages:
            if m.role == "tool":
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": m.tool_call_id or "",
                        "name": m.name or "tool",
                        "content": m.content,
                    }
                )
            elif m.role == "assistant":
                msg_dict: dict[str, Any] = {"role": "assistant"}
                msg_dict["content"] = m.content if m.content else None
                if m.tool_calls:
                    msg_dict["tool_calls"] = [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": (
                                    json.dumps(tc.arguments)
                                    if isinstance(tc.arguments, dict)
                                    else str(tc.arguments)
                                ),
                            },
                        }
                        for tc in m.tool_calls
                    ]
                messages.append(msg_dict)
            else:
                messages.append({"role": m.role, "content": m.content})

        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
        }

        if request.tools:
            payload["tools"] = [t.to_openai_dict() for t in request.tools]

        if request.tool_choice:
            payload["tool_choice"] = request.tool_choice

        # Strict JSON Schema vs JSON Object vs None.
        # Groq does NOT allow response_format combined with tools or streaming (`stream=True`).
        streaming = is_stream or bool(getattr(request, "stream", False))
        explicit_format = getattr(request, "response_format", None)
        schema_mode = getattr(request, "response_schema_mode", "json")

        if not streaming and not request.tools:
            if explicit_format is not None:
                payload["response_format"] = explicit_format
            elif schema_mode != "none" and request.response_schema is not None:
                if schema_mode in ("strict", "json"):
                    try:
                        payload["response_format"] = build_strict_groq_json_schema(
                            request.response_schema
                        )
                    except Exception:
                        payload["response_format"] = {"type": "json_object"}

        return payload

    def _parse_response(
        self,
        data: dict[str, Any],
        latency_ms: float,
        model: str,
        schema: type[BaseModel] | None,
    ) -> LLMResponse:
        choices = data.get("choices")
        if not choices:
            raise LLMUnavailableError(
                "Groq response contained no choices.", provider=self.provider_name
            )

        choice = choices[0]
        msg = choice.get("message", {})
        finish_reason = choice.get("finish_reason")
        content = msg.get("content") or ""
        if not content and msg.get("reasoning"):
            reasoning_text = msg.get("reasoning") or ""
            # When a structured JSON schema is expected and reasoning exhausted max_tokens
            # (empty content + finish_reason == "length"), do not substitute prose reasoning
            # as content unless it actually contains a JSON object; let the length-truncation
            # guard below raise LLMValidationError with empty raw_response so repair recovers cleanly.
            if schema is None or finish_reason != "length" or ("{" in reasoning_text and "}" in reasoning_text):
                content = reasoning_text

        raw_tool_calls = msg.get("tool_calls", [])
        tool_calls: list[LLMToolCall] = []
        for rtc in raw_tool_calls:
            fn = rtc.get("function", {})
            fn_name = fn.get("name", "")
            raw_args = fn.get("arguments", "{}")
            if isinstance(raw_args, dict):
                parsed_args = raw_args
            else:
                try:
                    parsed_args = json.loads(raw_args)
                except (json.JSONDecodeError, TypeError):
                    parsed_args = {}
            tool_calls.append(
                LLMToolCall(
                    id=rtc.get("id", ""),
                    name=fn_name,
                    arguments=parsed_args,
                )
            )

        usage = data.get("usage", {})

        if not content and not tool_calls:
            if finish_reason == "length" and schema is not None:
                raise LLMValidationError(
                    "Groq response truncated at max_tokens before emitting JSON content.",
                    raw_response="",
                    provider=self.provider_name,
                )
            raise LLMUnavailableError(
                "Groq response message contained no content or tool calls.",
                provider=self.provider_name,
            )

        if schema is not None and not tool_calls:
            self._validate_structured_output(content, schema)

        return LLMResponse(
            content=content,
            model=model,
            input_tokens=usage.get("prompt_tokens", 0),
            output_tokens=usage.get("completion_tokens", 0),
            latency_ms=round(latency_ms, 2),
            tool_calls=tool_calls if tool_calls else None,
            finish_reason=finish_reason,
            provider=self.provider_name,
        )

    async def generate_stream(self, request: LLMRequest) -> AsyncIterator[LLMResponseChunk]:
        """Stream tokens from Groq API via SSE (omits `response_format`, handles 401/403/429/5xx)."""
        resolved_model = self._resolve_model(request.model)
        payload = self._build_payload(request, resolved_model, is_stream=True)
        payload["stream"] = True
        self._apply_tpm_budget_clamp(payload, resolved_model)

        max_attempts = self._key_pool.max_attempts(self._max_retries)
        tried_keys: set[str] = set()
        last_error: LLMError | None = None

        async with self._semaphore:
            for attempt in range(1, max_attempts + 1):
                api_key = await self._key_pool.acquire(exclude=tried_keys)
                tried_keys.add(api_key)
                client = self._get_client()
                yielded_any = False

                try:
                    async with client.stream(
                        "POST",
                        _GROQ_CHAT_URL,
                        headers={
                            "Authorization": f"Bearer {api_key}",
                            "Content-Type": "application/json",
                            "Accept": "text/event-stream",
                        },
                        json=payload,
                    ) as resp:
                        if resp.status_code in (401, 403):
                            await self._key_pool.mark_invalid(api_key)
                            if attempt < max_attempts and self._key_pool.has_untried_healthy_key(tried_keys):
                                continue
                            raise LLMAuthenticationError(
                                f"Groq authentication failure (HTTP {resp.status_code}).",
                                status_code=resp.status_code,
                                provider=self.provider_name,
                            )

                        if resp.status_code == 429:
                            retry_after = _parse_retry_after(getattr(resp, "headers", None))
                            last_error = LLMRateLimitError(
                                "Groq rate limit exceeded during stream.",
                                retry_after=retry_after,
                                provider=self.provider_name,
                            )
                            logger.warning(
                                "groq_stream_rate_limit_rotating_key",
                                extra={"attempt": attempt, "key_id": key_id_for(api_key)},
                            )
                            cooldown = retry_after if retry_after is not None else parse_retry_after(getattr(resp, "headers", None), default=60.0)
                            await self._key_pool.mark_rate_limited(api_key, cooldown_seconds=cooldown)
                            if self._key_pool.has_untried_healthy_key(tried_keys):
                                continue
                            if attempt < max_attempts:
                                sleep_time = (
                                    min(retry_after, 5.0)
                                    if retry_after is not None
                                    else min(2.0 * attempt, 5.0)
                                )
                                await asyncio.sleep(sleep_time)
                            continue

                        if resp.status_code in _RETRYABLE_STATUS_CODES:
                            body = await resp.aread()
                            safe_body = _redact_key(
                                body.decode("utf-8", errors="replace")[:200],
                                self._api_keys,
                                api_key,
                            )
                            last_error = LLMUnavailableError(
                                f"Groq stream error (HTTP {resp.status_code}): {safe_body}",
                                status_code=resp.status_code,
                                provider=self.provider_name,
                            )
                            if attempt < max_attempts:
                                wait_time = _BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
                                await asyncio.sleep(wait_time)
                            continue

                        if resp.status_code != 200:
                            body = await resp.aread()
                            raw_body = body.decode("utf-8", errors="replace")
                            safe_body = _redact_key(
                                raw_body[:250],
                                self._api_keys,
                                api_key,
                            )
                            if resp.status_code == 413:
                                limit_tok, requested_tok = _parse_413_token_bounds(raw_body)
                                raise LLMPayloadTooLargeError(
                                    f"Groq payload too large (HTTP 413): {safe_body}",
                                    provider=self.provider_name,
                                    requested_tokens=requested_tok,
                                    limit_tokens=limit_tok,
                                )
                            raise LLMUnavailableError(
                                f"Groq stream error (HTTP {resp.status_code}): {safe_body}",
                                status_code=resp.status_code,
                                provider=self.provider_name,
                            )

                        chunk_idx = 0
                        async for line in resp.aiter_lines():
                            line_str = line.strip()
                            if not line_str.startswith("data:"):
                                continue
                            raw_data = line_str.removeprefix("data:").strip()
                            if not raw_data or raw_data == "[DONE]":
                                break
                            try:
                                chunk_json = json.loads(raw_data)
                            except (json.JSONDecodeError, TypeError):
                                continue

                            choices = chunk_json.get("choices", [])
                            if not choices:
                                continue
                            ch = choices[0]
                            delta_obj = ch.get("delta", {})
                            delta_text = delta_obj.get("content") or ""
                            finish_reason = ch.get("finish_reason")
                            usage = chunk_json.get("usage", {})

                            yielded_any = True
                            yield LLMResponseChunk(
                                delta=delta_text,
                                index=chunk_idx,
                                finish_reason=finish_reason,
                                model=resolved_model,
                                provider=self.provider_name,
                                input_tokens=usage.get("prompt_tokens", 0),
                                output_tokens=usage.get("completion_tokens", 0),
                            )
                            chunk_idx += 1
                        return
                except LLMAuthenticationError:
                    raise
                except httpx.TimeoutException as exc:
                    timeout_err = LLMTimeoutError(
                        _redact_key(str(exc), self._api_keys, api_key),
                        provider=self.provider_name,
                    )
                    if yielded_any:
                        raise timeout_err from exc
                    last_error = timeout_err
                    if attempt < max_attempts:
                        await asyncio.sleep(_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)))
                except httpx.RequestError as exc:
                    req_err = LLMUnavailableError(
                        f"Groq stream failed: {_redact_key(str(exc), self._api_keys, api_key)}",
                        provider=self.provider_name,
                    )
                    if yielded_any:
                        raise req_err from exc
                    last_error = req_err
                    if attempt < max_attempts:
                        await asyncio.sleep(_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1)))

        if last_error is not None:
            raise last_error
        raise LLMUnavailableError(
            f"Groq stream unavailable after {max_attempts} attempts.",
            provider=self.provider_name,
        )

    async def generate_with_tools(self, request: LLMToolRequest) -> LLMToolResponse:
        """Execute chat completion with tool-calling capabilities against Groq API."""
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

    @staticmethod
    def _validate_structured_output(content: str, schema: type[BaseModel]) -> None:
        validate_structured_payload(content, schema, provider="groq")


__all__ = ["GroqProvider", "build_strict_groq_json_schema"]
