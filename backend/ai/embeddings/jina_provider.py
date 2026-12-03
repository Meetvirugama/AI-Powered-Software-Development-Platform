"""
Jina Embedding Provider — Jina AI REST API Client.

Responsibilities:
- Embeds code chunks and search queries using `jina-embeddings-v2-base-code` (768 dimensions)
  against `https://api.jina.ai/v1/embeddings`.
- Supports asymmetric document (`retrieval.passage`) and query (`retrieval.query`) methods
  along with `EmbeddingProfile.jina_code_v1`.
- Validates HTTP 200 JSON payload shapes, index ordering, 768 dimensionality, finite numeric
  values, and L2 unit normalization on every returned vector.
- Handles bounded retries with full-jitter exponential backoff, `Retry-After` honoring,
  round-robin multi-key cooldown/rotation, distributed rate limiter acquisition per HTTP
  attempt, and process-local circuit breaking.
- Redacts API keys and Authorization bearer headers from all logs and error messages.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import os
import random
import re
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from opentelemetry import trace

from ai.key_pool import RedisAPIKeyPool, key_id_for, parse_retry_after

from .client import (
    AuthenticationError,
    CircuitState,
    DimensionMismatchError,
    EmbeddingCircuitBreaker,
    EmbeddingError,
    EmbeddingProfile,
    EmbeddingProvider,
    InvalidRequestError,
    InvalidVectorError,
    JinaTaskType,
    ProviderUnavailableError,
    RateLimitError,
    l2_normalize_vector,
)

__all__ = ["CircuitState", "EmbeddingCircuitBreaker", "JinaEmbeddingProvider"]

logger = logging.getLogger(__name__)

_DEFAULT_MODEL = "jina-embeddings-v2-base-code"
_DEFAULT_DIMENSIONS = 768
_DEFAULT_PROFILE_VERSION = "jina-code-v1"
_DEFAULT_TIMEOUT_SECONDS = 30.0
_MAX_RETRIES = 4
_MAX_ALLOWED_RETRIES = 5
_BACKOFF_BASE_SECONDS = 1.0
_MIN_RETRY_DELAY_SECONDS = 0.5
_DEFAULT_MAX_RETRY_DELAY_SECONDS = 30.0
_DEFAULT_KEY_COOLDOWN_SECONDS = 15.0
_DEFAULT_CIRCUIT_FAILURE_THRESHOLD = 5
_DEFAULT_CIRCUIT_COOLDOWN_SECONDS = 45.0
_MAX_BATCH_INPUTS = 100
_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
_JINA_EMBEDDINGS_URL = "https://api.jina.ai/v1/embeddings"

_BEARER_PATTERN = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9_\-\.=+/]+")
_JINA_KEY_PATTERN = re.compile(r"\bjina_[A-Za-z0-9_\-]{8,}\b")


def _redact_secrets(text: str, keys: Sequence[str] = (), extra_key: str | None = None) -> str:
    """Scrub all configured Jina API keys and Bearer tokens from error/log text."""
    if not text:
        return text
    out = text
    for key in keys:
        if key:
            out = out.replace(key, "[REDACTED]")
    if extra_key:
        out = out.replace(extra_key, "[REDACTED]")
    out = _BEARER_PATTERN.sub(r"\1[REDACTED]", out)
    out = _JINA_KEY_PATTERN.sub("[REDACTED]", out)
    return out


def _mask_key(api_key: str) -> str:
    if not api_key:
        return "none"
    if len(api_key) <= 8:
        return "***"
    return f"{api_key[:4]}...{api_key[-4:]}"


def _parse_retry_after(headers: Any) -> float | None:
    """Parse HTTP Retry-After header (seconds or HTTP-date), ignoring mock objects."""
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


def _normalize_task_type(task_type: JinaTaskType | str | None) -> str | None:
    if task_type is None:
        return None
    if isinstance(task_type, JinaTaskType):
        return task_type.value
    val = str(task_type).strip().lower()
    if not val:
        return None
    valid_values = {item.value for item in JinaTaskType}
    if val not in valid_values:
        raise ValueError(
            f"Unsupported Jina embedding task {task_type!r}. Must be one of: {sorted(valid_values)}"
        )
    return val


def _extract_ordered_vectors(body: Any, expected_count: int, *, provider_name: str) -> list[Any]:
    """Validate Jina HTTP 200 JSON schema and return raw embedding vectors in input order."""
    if not isinstance(body, dict):
        raise InvalidVectorError(
            "Jina response body must be a JSON object.",
            provider=provider_name,
        )

    data_raw = body.get("data")
    if not isinstance(data_raw, list) or len(data_raw) != expected_count:
        got = len(data_raw) if isinstance(data_raw, list) else type(data_raw).__name__
        raise EmbeddingError(
            f"Jina returned {got} embeddings for {expected_count} inputs.",
            retryable=False,
            status_code=200,
            provider=provider_name,
        )

    has_index = any(
        isinstance(item, dict) and "index" in item and item["index"] is not None
        for item in data_raw
    )
    if has_index:
        ordered: list[Any] = [None] * expected_count
        seen_indices: set[int] = set()
        for pos, item in enumerate(data_raw):
            if not isinstance(item, dict):
                raise InvalidVectorError(
                    f"Jina embedding entry at position {pos} must be an object.",
                    provider=provider_name,
                )
            idx = item.get("index")
            if (
                isinstance(idx, bool)
                or not isinstance(idx, int)
                or idx < 0
                or idx >= expected_count
            ):
                raise InvalidVectorError(
                    f"Jina embedding entry at position {pos} has invalid index {idx!r} for batch size {expected_count}.",
                    provider=provider_name,
                )
            if idx in seen_indices:
                raise InvalidVectorError(
                    f"Jina embedding response contains duplicate index {idx}.",
                    provider=provider_name,
                )
            seen_indices.add(idx)
            vec = item.get("embedding")
            if isinstance(vec, (str, bytes, bool)) or not isinstance(vec, Sequence):
                raise InvalidVectorError(
                    f"Jina embedding entry at index {idx} has missing or non-sequence 'embedding'.",
                    provider=provider_name,
                )
            ordered[idx] = vec
        if any(v is None for v in ordered):
            raise InvalidVectorError(
                "Jina embedding response is missing one or more positional indices.",
                provider=provider_name,
            )
        return ordered

    vectors: list[Any] = []
    for pos, item in enumerate(data_raw):
        if not isinstance(item, dict):
            raise InvalidVectorError(
                f"Jina embedding entry at position {pos} must be an object.",
                provider=provider_name,
            )
        vec = item.get("embedding")
        if isinstance(vec, (str, bytes, bool)) or not isinstance(vec, Sequence):
            raise InvalidVectorError(
                f"Jina embedding entry at position {pos} has missing or non-sequence 'embedding'.",
                provider=provider_name,
            )
        vectors.append(vec)
    return vectors


class JinaEmbeddingProvider(EmbeddingProvider):
    """
    Concrete EmbeddingProvider for the Jina AI Embeddings API (`https://api.jina.ai/v1/embeddings`).
    """

    def __init__(
        self,
        api_keys: Sequence[str] | None = None,
        model: str = _DEFAULT_MODEL,
        dimensions: int = _DEFAULT_DIMENSIONS,
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
        client: httpx.AsyncClient | None = None,
        max_retries: int = _MAX_RETRIES,
        profile_version: str = _DEFAULT_PROFILE_VERSION,
        task_type: JinaTaskType | str | None = None,
        document_task_type: JinaTaskType | str = JinaTaskType.RETRIEVAL_PASSAGE,
        query_task_type: JinaTaskType | str = JinaTaskType.RETRIEVAL_QUERY,
        redis: Any = None,
        key_pool: RedisAPIKeyPool | None = None,
        rate_limiter: Any = None,
        acquire_fn: Callable[[str], Any] | None = None,
        circuit_breaker: EmbeddingCircuitBreaker | None = None,
        max_retry_delay: float = _DEFAULT_MAX_RETRY_DELAY_SECONDS,
        retry_base_delay: float = _BACKOFF_BASE_SECONDS,
        key_cooldown_seconds: float = _DEFAULT_KEY_COOLDOWN_SECONDS,
        job_budget_seconds: float | None = None,
        circuit_failure_threshold: int = _DEFAULT_CIRCUIT_FAILURE_THRESHOLD,
        circuit_cooldown_seconds: float = _DEFAULT_CIRCUIT_COOLDOWN_SECONDS,
        *,
        api_key: str | None = None,
    ) -> None:
        raw_keys: list[str] = []
        if api_keys:
            raw_keys.extend(k.strip() for k in api_keys if k and k.strip())
        if api_key and api_key.strip():
            raw_keys.append(api_key.strip())
        if not raw_keys:
            env_single = os.getenv("JINA_API_KEY", "").strip()
            env_multi = os.getenv("JINA_API_KEYS", "").strip()
            if env_single:
                raw_keys.append(env_single)
            if env_multi:
                raw_keys.extend(k.strip() for k in env_multi.split(",") if k.strip())

        valid_keys = list(dict.fromkeys(raw_keys))
        if not valid_keys:
            raise ValueError("JinaEmbeddingProvider requires at least one non-empty JINA_API_KEY.")

        if isinstance(dimensions, bool) or not isinstance(dimensions, int):
            raise ValueError(
                f"JinaEmbeddingProvider requires integer dimensions=768, got {dimensions!r}."
            )
        if dimensions != _DEFAULT_DIMENSIONS:
            raise DimensionMismatchError(
                expected=_DEFAULT_DIMENSIONS,
                actual=dimensions,
                provider="jina",
            )

        clean_model = (model or "").strip() or _DEFAULT_MODEL
        lowered_model = clean_model.lower()
        if (
            any(
                tok in lowered_model
                for tok in ("gemini", "models/gemini", "text-embedding", "embedding-001", "openai")
            )
            or lowered_model in {"local", "local-embedding"}
            or lowered_model.startswith(("local/", "local-", "local_"))
        ):
            raise ValueError(
                f"Unsupported non-Jina embedding model '{clean_model}'. "
                "Only Jina embedding models (e.g. 'jina-embeddings-v2-base-code') are allowed."
            )
        clean_profile_ver = (profile_version or "").strip() or _DEFAULT_PROFILE_VERSION

        self._api_keys = valid_keys
        self._key_pool = key_pool or RedisAPIKeyPool(
            provider="jina_embeddings",
            api_keys=self._api_keys,
            redis=redis,
        )
        self._key_cooldowns: dict[str, float] = {}
        self._model = clean_model
        self._dimensions = dimensions
        self._timeout = float(timeout)
        self._external_client = client
        self._client: httpx.AsyncClient | None = None
        self._max_retries = max(1, min(int(max_retries), _MAX_ALLOWED_RETRIES))
        self._max_retry_delay = max(_MIN_RETRY_DELAY_SECONDS, float(max_retry_delay))
        self._retry_base_delay = max(_MIN_RETRY_DELAY_SECONDS, float(retry_base_delay))
        self._key_cooldown_seconds = max(0.0, float(key_cooldown_seconds))
        self._job_budget_seconds = (
            float(job_budget_seconds)
            if job_budget_seconds is not None and job_budget_seconds > 0
            else None
        )
        self._rate_limiter = rate_limiter
        self._acquire_fn = acquire_fn
        self._circuit_breaker = circuit_breaker or EmbeddingCircuitBreaker(
            failure_threshold=max(1, int(circuit_failure_threshold)),
            cooldown_seconds=max(1.0, float(circuit_cooldown_seconds)),
            provider="jina",
        )
        self._profile_version = clean_profile_ver
        self._task_type = _normalize_task_type(task_type)
        self._document_task_type = (
            _normalize_task_type(document_task_type) or JinaTaskType.RETRIEVAL_PASSAGE.value
        )
        self._query_task_type = (
            _normalize_task_type(query_task_type) or JinaTaskType.RETRIEVAL_QUERY.value
        )
        # Jina v2 cloud endpoints may reject `task` with HTTP 400/422 extra_forbidden;
        # once detected, latch it off for subsequent requests to avoid extra round-trips.
        self._task_rejected_by_api: bool = False
        self._total_requests: int = 0
        self._total_retries: int = 0
        self._total_failures: int = 0
        self._total_rate_limit_hits: int = 0
        self._last_batch_attempts: int = 0

    @property
    def handles_rate_limiting(self) -> bool:
        """True when this provider enforces per-HTTP-attempt rate-limit acquisition internally."""
        return self._rate_limiter is not None or self._acquire_fn is not None

    def attach_rate_limiter(self, rate_limiter: Any) -> None:
        """Wire a rate limiter into this provider so every HTTP attempt acquires quota."""
        if rate_limiter is not None and self._rate_limiter is None:
            self._rate_limiter = rate_limiter

    @property
    def circuit_breaker(self) -> EmbeddingCircuitBreaker:
        """Underlying circuit breaker protecting Jina embedding calls."""
        return self._circuit_breaker

    @property
    def circuit_state(self) -> str:
        """Current circuit breaker state string."""
        return self._circuit_breaker.state.value

    @property
    def metrics(self) -> dict[str, int]:
        """Return cumulative embedding HTTP request, retry, and failure counters."""
        return {
            "requests": self._total_requests,
            "retries": self._total_retries,
            "failures": self._total_failures,
            "rate_limit_hits": self._total_rate_limit_hits,
            "last_batch_attempts": self._last_batch_attempts,
        }

    def reset_metrics(self) -> None:
        """Reset cumulative provider request, retry, and failure counters."""
        self._total_requests = 0
        self._total_retries = 0
        self._total_failures = 0
        self._total_rate_limit_hits = 0
        self._last_batch_attempts = 0

    @property
    def embedding_dimensions(self) -> int:
        return self._dimensions

    @property
    def provider_name(self) -> str:
        return "jina"

    @property
    def model_name(self) -> str:
        return self._model

    @property
    def document_task_type(self) -> str:
        return self._document_task_type

    @property
    def query_task_type(self) -> str:
        return self._query_task_type

    @property
    def profile(self) -> EmbeddingProfile:
        return EmbeddingProfile.jina_code_v1(
            model=self._model,
            dimensions=self._dimensions,
            profile_version=self._profile_version,
            document_task_type=self._document_task_type,
            query_task_type=self._query_task_type,
            active_task_type=self._task_type or self._document_task_type,
        )

    def _get_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout, connect=10.0),
                limits=httpx.Limits(max_keepalive_connections=20, max_connections=50),
            )
        return self._client

    def _next_key(self) -> str:
        """Select next available key round-robin using the shared key pool."""
        return self._key_pool.acquire_sync()

    def _has_non_cooled_alternate_key(self, current_key: str) -> bool:
        now = time.monotonic()
        return self._key_pool.has_untried_healthy_key({current_key}) or any(
            k != current_key and self._key_cooldowns.get(k, 0.0) <= now for k in self._api_keys
        )

    def _mark_key_cooldown(self, api_key: str, cooldown_seconds: float) -> None:
        if cooldown_seconds <= 0:
            return
        until = time.monotonic() + cooldown_seconds
        prev = self._key_cooldowns.get(api_key, 0.0)
        if until > prev:
            self._key_cooldowns[api_key] = until

    def _compute_retry_delay(
        self,
        *,
        attempt: int,
        retry_after: float | None = None,
        job_deadline: float | None = None,
    ) -> float:
        """Compute bounded retry delay honoring Retry-After or full-jitter exponential backoff."""
        effective_cap = self._max_retry_delay
        if job_deadline is not None:
            remaining = max(0.0, job_deadline - time.monotonic())
            effective_cap = min(effective_cap, remaining)
        if effective_cap <= 0:
            return 0.0

        min_delay = min(_MIN_RETRY_DELAY_SECONDS, effective_cap)
        if retry_after is not None and retry_after > 0:
            return max(min_delay, min(retry_after, effective_cap))

        exp_upper = min(effective_cap, self._retry_base_delay * (2 ** max(0, attempt - 1)))
        exp_upper = max(min_delay, exp_upper)
        return random.uniform(min_delay, exp_upper)

    async def _acquire_rate_limit(self) -> None:
        """Acquire quota before an HTTP attempt when a rate limiter or acquire_fn is configured."""
        try:
            if self._acquire_fn is not None:
                res = self._acquire_fn(self.provider_name)
                if inspect.isawaitable(res):
                    await res
                return
            if self._rate_limiter is not None and hasattr(self._rate_limiter, "acquire"):
                await self._rate_limiter.acquire(self.provider_name)
        except EmbeddingError:
            raise
        except Exception as exc:
            safe_exc = _redact_secrets(str(exc), self._api_keys)
            raise RateLimitError(
                f"Embedding rate limiter exceeded or failed: {safe_exc}",
                provider=self.provider_name,
            ) from exc

    async def embed(self, text: str, *, task_type: JinaTaskType | str | None = None) -> list[float]:
        """Embed a single text snippet."""
        results = await self.embed_batch([text], task_type=task_type)
        if not results:
            raise EmbeddingError(
                "Jina returned empty embeddings for text.", provider=self.provider_name
            )
        return results[0]

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed repository document/code chunks with task='retrieval.passage'."""
        return await self.embed_batch(texts, task_type=self._document_task_type)

    async def embed_query(self, text: str) -> list[float]:
        """Embed a search query with task='retrieval.query'."""
        results = await self.embed_batch([text], task_type=self._query_task_type)
        if not results:
            raise EmbeddingError(
                "Jina returned empty embeddings for query.", provider=self.provider_name
            )
        return results[0]

    async def embed_batch(
        self,
        texts: Sequence[str],
        *,
        task_type: JinaTaskType | str | None = None,
    ) -> list[list[float]]:
        """Embed a sequence of texts using Jina's `/v1/embeddings` endpoint in batches of <=100."""
        if not texts:
            return []

        resolved_task_type = (
            _normalize_task_type(task_type) or self._task_type or self._document_task_type
        )
        text_list = list(texts)
        with trace.get_tracer(__name__).start_as_current_span(
            "embedding.batch", attributes={"embedding.batch_size": len(text_list)},
            record_exception=False, set_status_on_exception=False,
        ):
            results: list[list[float]] = []
            for i in range(0, len(text_list), _MAX_BATCH_INPUTS):
                chunk = text_list[i : i + _MAX_BATCH_INPUTS]
                chunk_embeddings = await self._embed_batch_direct(
                    chunk, task_type=resolved_task_type
                )
                results.extend(chunk_embeddings)
            return results

    def _log_payload(
        self,
        *,
        attempt: int,
        max_attempts: int,
        batch_size: int,
        retry_delay_s: float,
        status_code: int | None,
        key_masked: str,
        circuit_state: str,
        final_failure_reason: str | None = None,
    ) -> dict[str, Any]:
        return {
            "provider": self.provider_name,
            "model": self._model,
            "attempt": attempt,
            "max_attempts": max_attempts,
            "batch_size": batch_size,
            "retry_delay_s": round(float(retry_delay_s), 3),
            "status_code": status_code,
            "key_masked": key_masked,
            "circuit_state": circuit_state,
            "final_failure_reason": final_failure_reason,
        }

    def _parse_and_normalize_200(
        self,
        response: Any,
        *,
        expected_count: int,
        attempt: int,
        max_attempts: int,
        key_masked: str,
        is_probe: bool,
        api_key: str,
    ) -> list[list[float]]:
        try:
            body = response.json()
        except Exception as exc:
            self._total_failures += 1
            if is_probe:
                self._circuit_breaker.release_probe()
            safe_reason = f"Jina returned invalid JSON response: {_redact_secrets(str(exc), self._api_keys, api_key)}"
            logger.error(
                "jina_embedding_failed",
                extra=self._log_payload(
                    attempt=attempt,
                    max_attempts=max_attempts,
                    batch_size=expected_count,
                    retry_delay_s=0.0,
                    status_code=200,
                    key_masked=key_masked,
                    circuit_state=self._circuit_breaker.state.value,
                    final_failure_reason=safe_reason,
                ),
            )
            raise InvalidVectorError(safe_reason, provider=self.provider_name) from exc

        try:
            raw_vectors = _extract_ordered_vectors(
                body, expected_count, provider_name=self.provider_name
            )
            normalized: list[list[float]] = [
                l2_normalize_vector(vec, expected_dim=self._dimensions, provider=self.provider_name)
                for vec in raw_vectors
            ]
        except EmbeddingError as val_exc:
            self._total_failures += 1
            if is_probe:
                self._circuit_breaker.release_probe()
            safe_reason = _redact_secrets(str(val_exc), self._api_keys, api_key)
            logger.error(
                "jina_embedding_failed",
                extra=self._log_payload(
                    attempt=attempt,
                    max_attempts=max_attempts,
                    batch_size=expected_count,
                    retry_delay_s=0.0,
                    status_code=200,
                    key_masked=key_masked,
                    circuit_state=self._circuit_breaker.state.value,
                    final_failure_reason=safe_reason,
                ),
            )
            raise

        self._circuit_breaker.record_success()
        return normalized

    async def _embed_batch_direct(
        self,
        texts: list[str],
        *,
        task_type: str | None = None,
    ) -> list[list[float]]:
        """Embed up to 100 texts in one Jina `/v1/embeddings` call with rate limiting, retries & circuit breaker."""
        batch_size = len(texts)
        max_attempts = self._max_retries

        try:
            is_probe = self._circuit_breaker.before_call()
        except ProviderUnavailableError as cb_exc:
            self._total_failures += 1
            logger.warning(
                "jina_embedding_circuit_open",
                extra=self._log_payload(
                    attempt=0,
                    max_attempts=max_attempts,
                    batch_size=batch_size,
                    retry_delay_s=0.0,
                    status_code=503,
                    key_masked="none",
                    circuit_state=self._circuit_breaker.state.value,
                    final_failure_reason=_redact_secrets(str(cb_exc), self._api_keys),
                ),
            )
            raise

        payload: dict[str, Any] = {
            "model": self._model,
            "input": list(texts),
        }
        if task_type and not self._task_rejected_by_api:
            payload["task"] = task_type

        client = self._get_client()
        job_deadline = (
            time.monotonic() + self._job_budget_seconds
            if self._job_budget_seconds is not None
            else None
        )

        last_error: EmbeddingError | None = None
        max_attempts = self._key_pool.max_attempts(self._max_retries)
        tried_keys: set[str] = set()
        last_status_code: int | None = None
        last_key_masked = "none"
        last_attempt = 0

        try:
            for attempt in range(1, max_attempts + 1):
                last_attempt = attempt
                try:
                    await self._acquire_rate_limit()
                except EmbeddingError as rl_exc:
                    last_error = rl_exc
                    last_status_code = rl_exc.status_code
                    break

                api_key = await self._key_pool.acquire(exclude=tried_keys)
                tried_keys.add(api_key)
                last_key_masked = _mask_key(api_key)
                headers = {
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                }
                self._total_requests += 1
                self._last_batch_attempts = attempt
                if attempt > 1:
                    self._total_retries += 1

                retry_delay_s = 0.0
                try:
                    response = await client.post(
                        _JINA_EMBEDDINGS_URL, json=payload, headers=headers
                    )

                    if response.status_code in {400, 422} and "task" in payload:
                        raw_4xx = _redact_secrets(
                            str(getattr(response, "text", ""))[:400],
                            self._api_keys,
                            api_key,
                        )
                        err_lower = raw_4xx.lower()
                        is_task_unsupported = (
                            "extra inputs are not permitted" in err_lower
                            or "extra_forbidden" in err_lower
                            or (
                                "task" in err_lower
                                and any(
                                    tok in err_lower
                                    for tok in (
                                        "unsupported",
                                        "not supported",
                                        "unexpected",
                                        "unknown",
                                        "extra",
                                        "forbidden",
                                    )
                                )
                            )
                        )
                        if is_task_unsupported:
                            self._task_rejected_by_api = True
                            payload = {k: v for k, v in payload.items() if k != "task"}
                            logger.warning(
                                "jina_embedding_task_param_unsupported_retrying",
                                extra=self._log_payload(
                                    attempt=attempt,
                                    max_attempts=max_attempts,
                                    batch_size=batch_size,
                                    retry_delay_s=0.0,
                                    status_code=response.status_code,
                                    key_masked=last_key_masked,
                                    circuit_state=self._circuit_breaker.state.value,
                                    final_failure_reason=None,
                                ),
                            )
                            try:
                                await self._acquire_rate_limit()
                            except EmbeddingError as rl_exc:
                                last_error = rl_exc
                                last_status_code = rl_exc.status_code
                                break
                            self._total_requests += 1
                            response = await client.post(
                                _JINA_EMBEDDINGS_URL,
                                json=payload,
                                headers=headers,
                            )

                    if response.status_code == 200:
                        return self._parse_and_normalize_200(
                            response,
                            expected_count=len(texts),
                            attempt=attempt,
                            max_attempts=max_attempts,
                            key_masked=last_key_masked,
                            is_probe=is_probe,
                            api_key=api_key,
                        )

                    last_status_code = response.status_code

                    if response.status_code == 429:
                        self._total_rate_limit_hits += 1
                        retry_after = _parse_retry_after(getattr(response, "headers", None))
                        if retry_after is None:
                            parsed_ra = parse_retry_after(getattr(response, "headers", None), default=0.0)
                            retry_after = parsed_ra if parsed_ra > 0 else None
                        last_error = RateLimitError(
                            "Jina embedding rate limit exceeded (HTTP 429).",
                            retry_after=retry_after,
                            provider=self.provider_name,
                        )
                        retry_delay_s = (
                            self._compute_retry_delay(
                                attempt=attempt,
                                retry_after=retry_after,
                                job_deadline=job_deadline,
                            )
                            if attempt < max_attempts
                            else 0.0
                        )
                        cooldown = max(retry_after or 0.0, retry_delay_s, self._key_cooldown_seconds)
                        await self._key_pool.mark_rate_limited(api_key, cooldown_seconds=cooldown)
                        if attempt < max_attempts and self._key_pool.has_untried_healthy_key(tried_keys):
                            logger.warning(
                                "jina_embedding_rate_limit_rotating_key",
                                extra=self._log_payload(
                                    attempt=attempt,
                                    max_attempts=max_attempts,
                                    batch_size=batch_size,
                                    retry_delay_s=0.0,
                                    status_code=429,
                                    key_masked=key_id_for(api_key),
                                    circuit_state=self._circuit_breaker.state.value,
                                    final_failure_reason=None,
                                ),
                            )
                            continue
                        if attempt < max_attempts:
                            logger.warning(
                                "jina_embedding_retry",
                                extra=self._log_payload(
                                    attempt=attempt,
                                    max_attempts=max_attempts,
                                    batch_size=batch_size,
                                    retry_delay_s=retry_delay_s,
                                    status_code=429,
                                    key_masked=last_key_masked,
                                    circuit_state=self._circuit_breaker.state.value,
                                    final_failure_reason=None,
                                ),
                            )
                            if retry_delay_s > 0:
                                await asyncio.sleep(retry_delay_s)
                        continue

                    if response.status_code in {401, 403}:
                        await self._key_pool.mark_invalid(api_key)
                        safe_body = _redact_secrets(
                            str(getattr(response, "text", ""))[:200],
                            self._api_keys,
                            api_key,
                        )
                        err_msg = (
                            f"Jina authentication failed (HTTP {response.status_code}): {safe_body}"
                        )
                        last_error = AuthenticationError(
                            err_msg,
                            status_code=response.status_code,
                            provider=self.provider_name,
                        )
                        if attempt < max_attempts and self._key_pool.has_untried_healthy_key(tried_keys):
                            logger.warning(
                                "jina_embedding_retry",
                                extra=self._log_payload(
                                    attempt=attempt,
                                    max_attempts=max_attempts,
                                    batch_size=batch_size,
                                    retry_delay_s=0.0,
                                    status_code=response.status_code,
                                    key_masked=last_key_masked,
                                    circuit_state=self._circuit_breaker.state.value,
                                    final_failure_reason=None,
                                ),
                            )
                            continue
                        self._total_failures += 1
                        if is_probe:
                            self._circuit_breaker.release_probe()
                        logger.error(
                            "jina_embedding_failed",
                            extra=self._log_payload(
                                attempt=attempt,
                                max_attempts=max_attempts,
                                batch_size=batch_size,
                                retry_delay_s=0.0,
                                status_code=response.status_code,
                                key_masked=last_key_masked,
                                circuit_state=self._circuit_breaker.state.value,
                                final_failure_reason=err_msg,
                            ),
                        )
                        raise last_error

                    if response.status_code in _RETRYABLE_STATUS_CODES:
                        safe_body = _redact_secrets(
                            str(getattr(response, "text", ""))[:200],
                            self._api_keys,
                            api_key,
                        )
                        last_error = ProviderUnavailableError(
                            f"Jina embedding temporary failure (HTTP {response.status_code}): {safe_body}",
                            status_code=response.status_code,
                            provider=self.provider_name,
                        )
                    else:
                        self._total_failures += 1
                        if is_probe:
                            self._circuit_breaker.release_probe()
                        safe_body = _redact_secrets(
                            str(getattr(response, "text", ""))[:200],
                            self._api_keys,
                            api_key,
                        )
                        err_msg = f"Jina {response.status_code} Bad Request: {safe_body}"
                        logger.error(
                            "jina_embedding_failed",
                            extra=self._log_payload(
                                attempt=attempt,
                                max_attempts=max_attempts,
                                batch_size=batch_size,
                                retry_delay_s=0.0,
                                status_code=response.status_code,
                                key_masked=last_key_masked,
                                circuit_state=self._circuit_breaker.state.value,
                                final_failure_reason=err_msg,
                            ),
                        )
                        raise InvalidRequestError(
                            err_msg,
                            status_code=response.status_code,
                            provider=self.provider_name,
                        )

                except (StopIteration, StopAsyncIteration):
                    break
                except (httpx.TimeoutException, httpx.NetworkError, httpx.RequestError) as exc:
                    safe_err = _redact_secrets(str(exc), self._api_keys, api_key)
                    last_status_code = 503
                    last_error = ProviderUnavailableError(
                        f"Jina network or timeout error: {safe_err}",
                        status_code=503,
                        provider=self.provider_name,
                    )

                if attempt < max_attempts:
                    retry_delay_s = self._compute_retry_delay(
                        attempt=attempt,
                        retry_after=None,
                        job_deadline=job_deadline,
                    )
                    logger.warning(
                        "jina_embedding_retry",
                        extra=self._log_payload(
                            attempt=attempt,
                            max_attempts=max_attempts,
                            batch_size=batch_size,
                            retry_delay_s=retry_delay_s,
                            status_code=last_status_code,
                            key_masked=last_key_masked,
                            circuit_state=self._circuit_breaker.state.value,
                            final_failure_reason=None,
                        ),
                    )
                    if retry_delay_s > 0:
                        await asyncio.sleep(retry_delay_s)

            final_error: EmbeddingError = last_error or ProviderUnavailableError(
                f"Jina embedding unavailable after {max_attempts} attempts.",
                provider=self.provider_name,
            )
            new_state = self._circuit_breaker.record_failure()
            self._total_failures += 1
            logger.error(
                "jina_embedding_failed",
                extra=self._log_payload(
                    attempt=last_attempt,
                    max_attempts=max_attempts,
                    batch_size=batch_size,
                    retry_delay_s=0.0,
                    status_code=last_status_code or final_error.status_code,
                    key_masked=last_key_masked,
                    circuit_state=new_state.value,
                    final_failure_reason=_redact_secrets(str(final_error), self._api_keys),
                ),
            )
            raise final_error
        except asyncio.CancelledError:
            if is_probe:
                self._circuit_breaker.release_probe()
            raise
        except Exception:
            if is_probe:
                self._circuit_breaker.release_probe()
            raise

    async def aclose(self) -> None:
        """Release underlying HTTP client if internally owned."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def close(self) -> None:
        """Alias for aclose()."""
        await self.aclose()
