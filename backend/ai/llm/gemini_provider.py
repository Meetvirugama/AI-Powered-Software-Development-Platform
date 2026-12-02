"""
Gemini LLM Provider — Google Gemini REST API Client with Strict responseSchema.

Features:
- Direct, resilient HTTP client over Google's Generative Language REST API.
- Converts standardized ``LLMRequest`` to Gemini's ``system_instruction`` and ``contents`` format.
- Enforces provider-level structured outputs via ``responseMimeType: "application/json"`` and
  normalized ``responseSchema`` when ``request.response_schema`` is supplied (Issue 3).
- Round-robin key rotation across free-tier keys on rate-limits (HTTP 429).
- Normalizes output to ``LLMResponse`` with latency, token usage, and finish reasons.
- Translates API errors into structured ``LLMError`` hierarchy with API key redaction.
- Security (W2-S8): Sends API key via `x-goog-api-key` request header instead of URL query string.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
import copy
import json
import logging
import time
from typing import Any
import uuid

import httpx
from pydantic import BaseModel

from ai.key_pool import RedisAPIKeyPool, parse_retry_after

from .provider import LLMProvider
from .schemas import (
    LLMAuthenticationError,
    LLMError,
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

_GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})

_GEMINI_MODEL_ALIASES: dict[str, str] = {
    "gemini-2.0-flash-lite": "gemini-flash-lite-latest",
    "gemini-2.0-flash-lite-preview-02-05": "gemini-flash-lite-latest",
    "gemini-2.0-flash-lite-preview": "gemini-flash-lite-latest",
    "gemini-2.0-flash-lite-exp": "gemini-flash-lite-latest",
}

_ALLOWED_GEMINI_SCHEMA_KEYS: frozenset[str] = frozenset(
    {
        "type",
        "format",
        "description",
        "nullable",
        "enum",
        "items",
        "properties",
        "required",
    }
)


def _redact_key(text: str, key: str) -> str:
    if not text or not key:
        return text
    return text.replace(key, "[REDACTED]")


def build_strict_gemini_response_schema(schema_cls: type[BaseModel]) -> dict[str, Any]:
    """Convert a Pydantic BaseModel JSON schema into a Gemini-compatible `responseSchema`."""
    raw = copy.deepcopy(schema_cls.model_json_schema())
    defs = raw.pop("$defs", {}) or {}

    def _clean(node: Any, depth: int = 0) -> dict[str, Any]:
        if depth > 6 or not isinstance(node, dict):
            return {"type": "STRING"}

        if "$ref" in node:
            ref_name = str(node["$ref"]).split("/")[-1]
            if ref_name in defs:
                return _clean(defs[ref_name], depth + 1)
            return {"type": "OBJECT"}

        if "anyOf" in node or "oneOf" in node:
            variants = node.get("anyOf") or node.get("oneOf") or []
            non_null = [v for v in variants if isinstance(v, dict) and v.get("type") != "null"]
            has_null = any(isinstance(v, dict) and v.get("type") == "null" for v in variants)
            chosen = _clean(non_null[0], depth + 1) if non_null else {"type": "STRING"}
            if has_null:
                chosen["nullable"] = True
            return chosen

        out: dict[str, Any] = {}
        raw_type = node.get("type", "object" if "properties" in node else "string")
        if isinstance(raw_type, list):
            non_null_types = [t for t in raw_type if t != "null"]
            raw_type = non_null_types[0] if non_null_types else "string"
            out["nullable"] = True

        type_str = str(raw_type).upper()
        if type_str not in ("STRING", "NUMBER", "INTEGER", "BOOLEAN", "ARRAY", "OBJECT"):
            type_str = "STRING"
        out["type"] = type_str

        if "description" in node and isinstance(node["description"], str):
            out["description"] = node["description"]
        if "enum" in node and isinstance(node["enum"], list) and out["type"] == "STRING":
            out["enum"] = [str(v) for v in node["enum"] if v is not None]

        if out["type"] == "ARRAY":
            items_node = node.get("items")
            out["items"] = _clean(items_node, depth + 1) if isinstance(items_node, dict) else {"type": "STRING"}
        elif out["type"] == "OBJECT":
            props = node.get("properties")
            if isinstance(props, dict) and props:
                cleaned_props = {k: _clean(v, depth + 1) for k, v in props.items()}
                out["properties"] = cleaned_props
                req_list = node.get("required")
                if isinstance(req_list, list):
                    out["required"] = [k for k in req_list if k in cleaned_props]
                else:
                    out["required"] = list(cleaned_props.keys())

        return {k: v for k, v in out.items() if k in _ALLOWED_GEMINI_SCHEMA_KEYS}

    return _clean(raw)


class GeminiProvider(LLMProvider):
    """
    Inference adapter for Google Gemini models via official REST API.
    """

    def __init__(
        self,
        api_keys: Sequence[str],
        default_model: str = "gemini-flash-lite-latest",
        timeout_seconds: float = 30.0,
        max_retries: int = 3,
        client: httpx.AsyncClient | None = None,
        concurrency_limit: int = 50,
        redis: Any = None,
        key_pool: RedisAPIKeyPool | None = None,
    ) -> None:
        valid_keys = [k.strip() for k in api_keys if k and k.strip()]
        if not valid_keys:
            raise ValueError("GeminiProvider requires at least one non-empty API key.")

        self._api_keys = valid_keys
        self._key_pool = key_pool or RedisAPIKeyPool(
            provider="gemini",
            api_keys=self._api_keys,
            redis=redis,
        )
        self._default_model = _GEMINI_MODEL_ALIASES.get(default_model, default_model)
        self._timeout_seconds = timeout_seconds
        self._max_retries = max_retries
        self._external_client = client
        self._client: httpx.AsyncClient | None = None
        self._semaphore = asyncio.Semaphore(concurrency_limit)

    @property
    def provider_name(self) -> str:
        return "gemini"

    def _resolve_model(self, model: str | None) -> str:
        """Resolve requested model identifier to canonical Gemini model name."""
        requested = (model or "").strip()
        if (
            not requested
            or requested == "default"
            or requested.startswith(("gpt-", "openai/"))
        ):
            return self._default_model
        bare = requested.removeprefix("models/")
        if bare in (
            "gemini-2.0-flash-lite",
            "models/gemini-2.0-flash-lite",
            "gemini-2.5-flash",
            "models/gemini-2.5-flash",
        ):
            return "gemini-3.8-flash"
        return _GEMINI_MODEL_ALIASES.get(bare, bare)

    @property
    def default_model(self) -> str:
        return self._default_model

    def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout_seconds, connect=10.0),
                limits=httpx.Limits(max_keepalive_connections=20, max_connections=50),
            )
        return self._client

    def _next_key(self) -> str:
        return self._key_pool.acquire_sync()

    def _build_payload(self, request: LLMRequest) -> tuple[dict[str, Any], str]:
        """Convert LLMRequest into Gemini JSON payload including messages, schema, and tools."""
        system_instructions: list[str] = []
        contents: list[dict[str, Any]] = []

        for msg in request.messages:
            if msg.role == "system":
                system_instructions.append(msg.content)
            elif msg.role == "user":
                contents.append({"role": "user", "parts": [{"text": msg.content}]})
            elif msg.role == "assistant":
                parts: list[dict[str, Any]] = []
                if msg.content:
                    parts.append({"text": msg.content})
                if msg.tool_calls:
                    for tc in msg.tool_calls:
                        parts.append({"functionCall": {"name": tc.name, "args": tc.arguments}})
                if not parts:
                    parts.append({"text": ""})
                contents.append({"role": "model", "parts": parts})
            elif msg.role == "tool":
                resp_content: Any
                try:
                    resp_content = json.loads(msg.content)
                except (json.JSONDecodeError, TypeError):
                    resp_content = {"output": msg.content}
                fr_part = {
                    "functionResponse": {
                        "name": msg.name or "tool",
                        "response": {"name": msg.name or "tool", "content": resp_content},
                    }
                }
                if contents and contents[-1].get("role") == "function":
                    contents[-1]["parts"].append(fr_part)
                else:
                    contents.append({
                        "role": "function",
                        "parts": [fr_part],
                    })

        model_name = self._resolve_model(request.model)

        payload: dict[str, Any] = {"contents": contents}

        if system_instructions:
            payload["system_instruction"] = {
                "parts": [{"text": "\n\n".join(system_instructions)}]
            }

        # Tool declarations
        if request.tools:
            function_declarations = [t.to_gemini_dict() for t in request.tools]
            payload["tools"] = [{"functionDeclarations": function_declarations}]

        if request.tool_choice:
            tc = request.tool_choice
            if isinstance(tc, str):
                mode_map = {"auto": "AUTO", "none": "NONE", "required": "ANY", "any": "ANY"}
                mode = mode_map.get(tc.lower(), "AUTO")
                payload["toolConfig"] = {"functionCallingConfig": {"mode": mode}}
            elif isinstance(tc, dict):
                payload["toolConfig"] = tc

        generation_config: dict[str, Any] = {}
        if request.temperature is not None:
            generation_config["temperature"] = request.temperature
        if request.max_tokens is not None:
            generation_config["maxOutputTokens"] = request.max_tokens

        # Structured schema output (only when tools are not used, as Gemini does not allow simultaneous responseSchema with tools)
        schema_mode = getattr(request, "response_schema_mode", "json")
        if not request.tools and schema_mode != "none":
            if getattr(request, "response_schema", None) is not None or getattr(request, "response_format", None):
                generation_config["responseMimeType"] = "application/json"
                if schema_mode in ("strict", "json") and getattr(request, "response_schema", None) is not None:
                    try:
                        generation_config["responseSchema"] = build_strict_gemini_response_schema(
                            request.response_schema  # type: ignore[arg-type]
                        )
                    except Exception as exc:
                        logger.debug("gemini_schema_build_failed: %s", exc)

        if generation_config:
            payload["generationConfig"] = generation_config

        return payload, model_name

    async def generate(self, request: LLMRequest) -> LLMResponse:
        """Execute chat completion against Gemini API with retry, tool-calling, & key rotation."""
        async with self._semaphore:
            payload, model = self._build_payload(request)
            client = self._get_client()

            last_error: Exception | None = None
            start_time = time.monotonic()
            max_attempts = self._key_pool.max_attempts(self._max_retries)
            tried_keys: set[str] = set()

            for attempt in range(max_attempts):
                current_key = await self._key_pool.acquire(exclude=tried_keys)
                tried_keys.add(current_key)
                url = f"{_GEMINI_API_BASE}/{model}:generateContent"
                headers = {"x-goog-api-key": current_key}

                try:
                    response = await client.post(url, json=payload, headers=headers)

                    # If Gemini rejects a complex responseSchema with HTTP 400, fallback to responseMimeType only
                    if (
                        response.status_code == 400
                        and "generationConfig" in payload
                        and "responseSchema" in payload["generationConfig"]
                        and ("response_schema" in response.text.lower() or "schema" in response.text.lower())
                    ):
                        fallback_payload = copy.deepcopy(payload)
                        fallback_payload["generationConfig"].pop("responseSchema", None)
                        retry_resp = await client.post(url, json=fallback_payload, headers=headers)
                        if retry_resp.status_code == 200:
                            response = retry_resp

                    if response.status_code == 200:
                        data = response.json()
                        latency_ms = (time.monotonic() - start_time) * 1000.0

                        candidates = data.get("candidates", [])
                        if not candidates:
                            raise LLMValidationError(
                                f"Gemini returned 0 candidates: {data}",
                                provider=self.provider_name,
                            )

                        candidate = candidates[0]
                        content_parts = candidate.get("content", {}).get("parts", [])
                        text_fragments: list[str] = []
                        tool_calls: list[LLMToolCall] = []

                        for p in content_parts:
                            if p.get("text"):
                                text_fragments.append(p["text"])
                            if "functionCall" in p:
                                fc = p["functionCall"]
                                fn_name = fc.get("name", "")
                                fn_args = fc.get("args", {})
                                if not isinstance(fn_args, dict):
                                    try:
                                        fn_args = json.loads(str(fn_args))
                                    except (json.JSONDecodeError, TypeError):
                                        fn_args = {}
                                call_id = f"call_{uuid.uuid4().hex[:10]}"
                                tool_calls.append(
                                    LLMToolCall(
                                        id=call_id,
                                        name=fn_name,
                                        arguments=fn_args,
                                    )
                                )

                        content_text = "".join(text_fragments)
                        finish_reason = candidate.get("finishReason")
                        usage = data.get("usageMetadata", {})
                        input_tokens = usage.get("promptTokenCount", 0)
                        output_tokens = usage.get("candidatesTokenCount", 0)

                        if request.response_schema is not None and not tool_calls:
                            self._validate_structured_output(content_text, request.response_schema)

                        return LLMResponse(
                            content=content_text,
                            model=model,
                            input_tokens=input_tokens,
                            output_tokens=output_tokens,
                            latency_ms=round(latency_ms, 2),
                            tool_calls=tool_calls if tool_calls else None,
                            finish_reason=finish_reason,
                            provider=self.provider_name,
                        )

                    if response.status_code in (401, 403):
                        error_msg = _redact_key(response.text, current_key)
                        logger.error("gemini_auth_failed", extra={"status": response.status_code, "body": error_msg[:200]})
                        await self._key_pool.mark_invalid(current_key)
                        last_error = LLMAuthenticationError(
                            f"Gemini authentication failed (HTTP {response.status_code})",
                            status_code=response.status_code,
                            provider=self.provider_name,
                        )
                        if attempt + 1 < max_attempts and self._key_pool.has_untried_healthy_key(tried_keys):
                            continue
                        raise last_error

                    if response.status_code == 429:
                        logger.warning("gemini_rate_limited", extra={"attempt": attempt + 1})
                        cooldown = parse_retry_after(getattr(response, "headers", None), default=60.0)
                        await self._key_pool.mark_rate_limited(current_key, cooldown_seconds=cooldown)
                        last_error = LLMRateLimitError(
                            "Gemini rate limit exceeded (HTTP 429)",
                            provider=self.provider_name,
                        )
                        if self._key_pool.has_untried_healthy_key(tried_keys):
                            continue
                        if attempt + 1 < max_attempts:
                            await asyncio.sleep(0.1)
                        continue

                    if response.status_code in _RETRYABLE_STATUS_CODES:
                        safe_body = _redact_key(response.text[:200], current_key)
                        logger.warning("gemini_transient_error", extra={"status": response.status_code, "attempt": attempt + 1})
                        last_error = LLMUnavailableError(
                            f"Gemini service error (HTTP {response.status_code}): {safe_body}",
                            status_code=response.status_code,
                            provider=self.provider_name,
                        )
                        await asyncio.sleep(1.0 * (attempt + 1))
                        continue

                    safe_body = _redact_key(response.text[:300], current_key)
                    if response.status_code == 404:
                        if (
                            attempt == 0
                            and model != "gemini-3.8-flash"
                            and ("no longer available" in safe_body.lower() or "not found" in safe_body.lower())
                        ):
                            logger.warning(
                                "gemini_model_retired_auto_migrating",
                                extra={"old_model": model, "new_model": "gemini-3.8-flash"},
                            )
                            model = "gemini-3.8-flash"
                            continue
                        raise LLMUnavailableError(
                            f"Gemini model unavailable (HTTP 404): {safe_body}",
                            status_code=404,
                            provider=self.provider_name,
                        )

                    raise LLMError(
                        f"Gemini API error (HTTP {response.status_code}): {safe_body}",
                        status_code=response.status_code,
                        provider=self.provider_name,
                    )

                except httpx.TimeoutException as exc:
                    safe_err = _redact_key(str(exc), current_key)
                    last_error = LLMTimeoutError(f"Gemini request timed out: {safe_err}", provider=self.provider_name)
                    logger.warning("gemini_timeout", extra={"attempt": attempt + 1, "error": safe_err})
                    await asyncio.sleep(0.5)
                except httpx.TransportError as exc:
                    safe_err = _redact_key(str(exc), current_key)
                    last_error = LLMUnavailableError(f"Gemini network error: {safe_err}", provider=self.provider_name)
                    logger.warning("gemini_network_error", extra={"attempt": attempt + 1, "error": safe_err})
                    await asyncio.sleep(0.5)

            if isinstance(last_error, LLMError):
                raise last_error
            raise LLMUnavailableError(f"Gemini failed after {max_attempts} attempts.", provider=self.provider_name)

    async def generate_stream(
        self, request: LLMRequest
    ) -> AsyncIterator[LLMResponseChunk]:
        """Stream tokens from Gemini SSE endpoint (:streamGenerateContent?alt=sse)."""
        async with self._semaphore:
            payload, model = self._build_payload(request)
            client = self._get_client()
            url = f"{_GEMINI_API_BASE}/{model}:streamGenerateContent?alt=sse"
            max_attempts = self._key_pool.max_attempts(self._max_retries)
            tried_keys: set[str] = set()

            for attempt in range(max_attempts):
                current_key = await self._key_pool.acquire(exclude=tried_keys)
                tried_keys.add(current_key)
                headers = {
                    "x-goog-api-key": current_key,
                    "Accept": "text/event-stream",
                }
                try:
                    async with client.stream("POST", url, json=payload, headers=headers) as resp:
                        if resp.status_code != 200:
                            if resp.status_code in (401, 403):
                                await self._key_pool.mark_invalid(current_key)
                                if attempt + 1 < max_attempts and self._key_pool.has_untried_healthy_key(tried_keys):
                                    continue
                                raise LLMAuthenticationError(
                                    f"Gemini authentication failed (HTTP {resp.status_code})",
                                    status_code=resp.status_code,
                                    provider=self.provider_name,
                                )
                            if resp.status_code == 429:
                                cooldown = parse_retry_after(getattr(resp, "headers", None), default=60.0)
                                await self._key_pool.mark_rate_limited(current_key, cooldown_seconds=cooldown)
                                if attempt + 1 < max_attempts:
                                    if not self._key_pool.has_untried_healthy_key(tried_keys):
                                        await asyncio.sleep(0.1)
                                    continue
                            body = await resp.aread()
                            safe_body = _redact_key(body.decode("utf-8", errors="replace")[:300], current_key)
                            if (
                                resp.status_code == 404
                                and attempt == 0
                                and model != "gemini-3.8-flash"
                                and ("no longer available" in safe_body.lower() or "not found" in safe_body.lower())
                            ):
                                logger.warning(
                                    "gemini_stream_model_retired_auto_migrating",
                                    extra={"old_model": model, "new_model": "gemini-3.8-flash"},
                                )
                                model = "gemini-3.8-flash"
                                url = f"{_GEMINI_API_BASE}/{model}:streamGenerateContent?alt=sse"
                                continue
                            raise LLMUnavailableError(
                                f"Gemini stream error (HTTP {resp.status_code}): {safe_body}",
                                status_code=resp.status_code,
                                provider=self.provider_name,
                            )

                        chunk_idx = 0
                        async for line in resp.aiter_lines():
                            line_str = line.strip()
                            if not line_str.startswith("data:"):
                                continue
                            raw_json = line_str.removeprefix("data:").strip()
                            if not raw_json:
                                continue
                            try:
                                chunk_data = json.loads(raw_json)
                            except (json.JSONDecodeError, TypeError):
                                continue

                            candidates = chunk_data.get("candidates", [])
                            if not candidates:
                                continue
                            cand = candidates[0]
                            parts = cand.get("content", {}).get("parts", [])
                            text_delta = "".join(p.get("text", "") for p in parts if "text" in p)
                            finish_reason = cand.get("finishReason")
                            usage = chunk_data.get("usageMetadata", {})

                            yield LLMResponseChunk(
                                delta=text_delta,
                                index=chunk_idx,
                                finish_reason=finish_reason,
                                model=model,
                                provider=self.provider_name,
                                input_tokens=usage.get("promptTokenCount", 0),
                                output_tokens=usage.get("candidatesTokenCount", 0),
                            )
                            chunk_idx += 1
                        return
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    if attempt + 1 >= max_attempts:
                        raise LLMUnavailableError(f"Gemini stream failed: {exc}", provider=self.provider_name) from exc
                    await asyncio.sleep(0.5)

    async def generate_with_tools(self, request: LLMToolRequest) -> LLMToolResponse:
        """Execute chat completion with tool-calling capabilities against Gemini REST API."""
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

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    @staticmethod
    def _validate_structured_output(content: str, schema: type[BaseModel]) -> None:
        validate_structured_payload(content, schema, provider="gemini")


__all__ = ["GeminiProvider", "_redact_key", "build_strict_gemini_response_schema"]
