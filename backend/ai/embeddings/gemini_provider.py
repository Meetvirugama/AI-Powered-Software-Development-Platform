"""
Gemini Embedding Provider — Google Gemini REST API Client.

Responsibilities:
- Embeds text and code chunks using Google's `gemini-embedding-001` model.
- Supports specified output dimensionality (default: 768 to match pgvector schema).
- Supports official Gemini taskType values (`RETRIEVAL_DOCUMENT` for corpus indexing,
  `CODE_RETRIEVAL_QUERY` for code search queries) and EmbeddingProfile v2.
- Automatic round-robin key rotation across free-tier API keys on rate-limits (HTTP 429).
- Translates Google API errors into structured `EmbeddingError` hierarchy.
- Connection pooling via shared or managed `httpx.AsyncClient`.
- Security (W2-S8): Sends API key via `x-goog-api-key` request header instead of URL query string.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import os
import random
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from ai.key_pool import RedisAPIKeyPool, key_id_for, parse_retry_after

from .client import (
    AuthenticationError,
    CircuitState,
    EmbeddingCircuitBreaker,
    EmbeddingError,
    EmbeddingProfile,
    EmbeddingProvider,
    GeminiTaskType,
    InvalidRequestError,
    ProviderUnavailableError,
    RateLimitError,
)

__all__ = ["CircuitState", "EmbeddingCircuitBreaker", "GeminiEmbeddingProvider"]

logger = logging.getLogger(__name__)

_DEFAULT_MODEL = "models/gemini-embedding-001"
_DEFAULT_DIMENSIONS = 768
_DEFAULT_TIMEOUT_SECONDS = 30.0
_MAX_RETRIES = 3
_MAX_ALLOWED_RETRIES = 5
_BACKOFF_BASE_SECONDS = 1.0
_MIN_RETRY_DELAY_SECONDS = 0.5
_DEFAULT_MAX_RETRY_DELAY_SECONDS = 30.0
_DEFAULT_KEY_COOLDOWN_SECONDS = 15.0
_DEFAULT_CIRCUIT_FAILURE_THRESHOLD = 5
_DEFAULT_CIRCUIT_COOLDOWN_SECONDS = 45.0
_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
_GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"


def _redact_key(text: str, key: str) -> str:
    if not text or not key:
        return text
    return text.replace(key, "[REDACTED]")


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


def _normalize_task_type(task_type: GeminiTaskType | str | None) -> str | None:
    if task_type is None:
        return None
    if isinstance(task_type, GeminiTaskType):
        return task_type.value
    val = str(task_type).strip().upper()
    if not val:
        return None
    # Validate against official GeminiTaskType enum values
    valid_values = {item.value for item in GeminiTaskType}
    if val not in valid_values:
        raise ValueError(
            f"Unsupported Gemini embedding taskType {task_type!r}. "
            f"Must be one of: {sorted(valid_values)}"
        )
    return val


class GeminiEmbeddingProvider(EmbeddingProvider):
    """
    Concrete EmbeddingProvider for Google Gemini Embeddings API.

    Args:
        api_keys: List of Gemini API keys. Falls back to `GEMINI_API_KEYS` or `GEMINI_API_KEY`.
        model: Model identifier (default: `models/gemini-embedding-001`).
        dimensions: Expected output dimensionality (default: 768).
        timeout: Per-request timeout in seconds (default: 30.0).
        client: Optional shared `httpx.AsyncClient` for connection pooling.
        max_retries: Maximum retry attempts per sub-batch (default: 3).
        profile_version: Profile version ('v1' or 'v2'; default 'v1' for legacy callers, 'v2' when configured).
        task_type: Optional explicit default `taskType` for generic `embed`/`embed_batch` calls.
        document_task_type: Verified Gemini taskType for indexing documents (`RETRIEVAL_DOCUMENT`).
        query_task_type: Verified Gemini taskType for code search queries (`CODE_RETRIEVAL_QUERY`).
    """

    def __init__(
        self,
        api_keys: Sequence[str] | None = None,
        model: str = _DEFAULT_MODEL,
        dimensions: int = _DEFAULT_DIMENSIONS,
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
        client: httpx.AsyncClient | None = None,
        max_retries: int = _MAX_RETRIES,
        profile_version: str = "v1",
        task_type: GeminiTaskType | str | None = None,
        document_task_type: GeminiTaskType | str = GeminiTaskType.RETRIEVAL_DOCUMENT,
        query_task_type: GeminiTaskType | str = GeminiTaskType.CODE_RETRIEVAL_QUERY,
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
    ) -> None:
        if api_keys:
            valid_keys = [k.strip() for k in api_keys if k and k.strip()]
        else:
            keys_str = os.getenv("GEMINI_API_KEYS", "") or os.getenv("GEMINI_API_KEY", "")
            valid_keys = [k.strip() for k in keys_str.split(",") if k.strip()]

        if not valid_keys:
            raise ValueError("GeminiEmbeddingProvider requires at least one non-empty API key.")

        self._api_keys = valid_keys
        self._key_pool = key_pool or RedisAPIKeyPool(
            provider="gemini_embeddings",
            api_keys=self._api_keys,
            redis=redis,
        )
        self._model = model if model.startswith("models/") else f"models/{model}"
        self._dimensions = dimensions
        self._timeout = timeout
        self._external_client = client
        self._client: httpx.AsyncClient | None = None
        self._max_retries = max(1, min(int(max_retries), _MAX_ALLOWED_RETRIES))
        self._max_retry_delay = max(_MIN_RETRY_DELAY_SECONDS, float(max_retry_delay))
        self._retry_base_delay = max(_MIN_RETRY_DELAY_SECONDS, float(retry_base_delay))
        self._key_cooldown_seconds = max(0.0, float(key_cooldown_seconds))
        self._job_budget_seconds = (
            float(job_budget_seconds) if job_budget_seconds is not None and job_budget_seconds > 0 else None
        )
        self._rate_limiter = rate_limiter
        self._acquire_fn = acquire_fn
        self._circuit_breaker = circuit_breaker or EmbeddingCircuitBreaker(
            failure_threshold=max(1, int(circuit_failure_threshold)),
            cooldown_seconds=max(1.0, float(circuit_cooldown_seconds)),
            provider="gemini",
        )
        self._profile_version = profile_version
        self._task_type = _normalize_task_type(task_type)
        self._document_task_type = (
            _normalize_task_type(document_task_type) or GeminiTaskType.RETRIEVAL_DOCUMENT.value
        )
        self._query_task_type = (
            _normalize_task_type(query_task_type) or GeminiTaskType.CODE_RETRIEVAL_QUERY.value
        )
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
        """Underlying circuit breaker protecting Gemini embedding calls."""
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

    @classmethod
    def v2(
        cls,
        api_keys: Sequence[str] | None = None,
        model: str = _DEFAULT_MODEL,
        dimensions: int = _DEFAULT_DIMENSIONS,
        timeout: float = _DEFAULT_TIMEOUT_SECONDS,
        client: httpx.AsyncClient | None = None,
        max_retries: int = _MAX_RETRIES,
        redis: Any = None,
        key_pool: RedisAPIKeyPool | None = None,
        rate_limiter: Any = None,
        acquire_fn: Callable[[str], Any] | None = None,
        circuit_breaker: EmbeddingCircuitBreaker | None = None,
        max_retry_delay: float = _DEFAULT_MAX_RETRY_DELAY_SECONDS,
        circuit_failure_threshold: int = _DEFAULT_CIRCUIT_FAILURE_THRESHOLD,
        circuit_cooldown_seconds: float = _DEFAULT_CIRCUIT_COOLDOWN_SECONDS,
    ) -> GeminiEmbeddingProvider:
        """Factory constructing a v2 GeminiEmbeddingProvider with verified task types."""
        return cls(
            api_keys=api_keys,
            model=model,
            dimensions=dimensions,
            timeout=timeout,
            client=client,
            max_retries=max_retries,
            profile_version="v2",
            document_task_type=GeminiTaskType.RETRIEVAL_DOCUMENT,
            query_task_type=GeminiTaskType.CODE_RETRIEVAL_QUERY,
            redis=redis,
            key_pool=key_pool,
            rate_limiter=rate_limiter,
            acquire_fn=acquire_fn,
            circuit_breaker=circuit_breaker,
            max_retry_delay=max_retry_delay,
            circuit_failure_threshold=circuit_failure_threshold,
            circuit_cooldown_seconds=circuit_cooldown_seconds,
        )

    @property
    def embedding_dimensions(self) -> int:
        return self._dimensions

    @property
    def provider_name(self) -> str:
        return "gemini"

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
        if self._profile_version == "v2":
            return EmbeddingProfile.v2_gemini(
                model=self._model,
                dimensions=self._dimensions,
                document_task_type=self._document_task_type,
                query_task_type=self._query_task_type,
                active_task_type=self._task_type or self._document_task_type,
            )
        return EmbeddingProfile(
            provider=self.provider_name,
            model=self._model,
            dimensions=self._dimensions,
            normalization=True,
            distance_metric="cosine",
            profile_version=self._profile_version,
            document_task_type=self._task_type,
            query_task_type=self._task_type,
            active_task_type=self._task_type,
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
        return self._key_pool.has_untried_healthy_key({current_key})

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
            raise RateLimitError(
                f"Embedding rate limiter exceeded or failed: {exc}",
                provider=self.provider_name,
            ) from exc

    async def embed(self, text: str, *, task_type: GeminiTaskType | str | None = None) -> list[float]:
        """Embed a single text snippet."""
        results = await self.embed_batch([text], task_type=task_type)
        if not results:
            raise EmbeddingError("Gemini returned empty embeddings for text.", provider=self.provider_name)
        return results[0]

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed repository document/code chunks with taskType=RETRIEVAL_DOCUMENT."""
        return await self.embed_batch(texts, task_type=self._document_task_type)

    async def embed_query(self, text: str) -> list[float]:
        """Embed a search query with taskType=CODE_RETRIEVAL_QUERY."""
        results = await self.embed_batch([text], task_type=self._query_task_type)
        if not results:
            raise EmbeddingError("Gemini returned empty embeddings for query.", provider=self.provider_name)
        return results[0]

    async def embed_batch(
        self,
        texts: Sequence[str],
        *,
        task_type: GeminiTaskType | str | None = None,
    ) -> list[list[float]]:
        """
        Embed a sequence of texts using Gemini's batchEmbedContents endpoint.

        Args:
            texts: List of strings to embed.
            task_type: Optional taskType override for this batch.

        Returns:
            List of float vectors, length matching `texts`, each with length `embedding_dimensions`.
        """
        if not texts:
            return []

        resolved_task_type = _normalize_task_type(task_type) or self._task_type
        if resolved_task_type is None and self._profile_version == "v2":
            resolved_task_type = self._document_task_type

        # Gemini batchEmbedContents endpoint handles up to 100 per call
        text_list = list(texts)
        if len(text_list) > 100:
            results: list[list[float]] = []
            for i in range(0, len(text_list), 100):
                chunk = text_list[i : i + 100]
                chunk_embeddings = await self._embed_batch_direct(chunk, task_type=resolved_task_type)
                results.extend(chunk_embeddings)
            return results

        return await self._embed_batch_direct(text_list, task_type=resolved_task_type)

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

    async def _embed_batch_direct(
        self,
        texts: list[str],
        *,
        task_type: str | None = None,
    ) -> list[list[float]]:
        """Embed up to 100 texts in a single batchEmbedContents call with rate limiting, retries & circuit breaker."""
        batch_size = len(texts)
        max_attempts = self._max_retries

        try:
            is_probe = self._circuit_breaker.before_call()
        except ProviderUnavailableError as cb_exc:
            self._total_failures += 1
            logger.warning(
                "gemini_embedding_circuit_open",
                extra=self._log_payload(
                    attempt=0,
                    max_attempts=max_attempts,
                    batch_size=batch_size,
                    retry_delay_s=0.0,
                    status_code=503,
                    key_masked="none",
                    circuit_state=self._circuit_breaker.state.value,
                    final_failure_reason=str(cb_exc),
                ),
            )
            raise

        requests_payload: list[dict[str, Any]] = []
        for t in texts:
            req_item: dict[str, Any] = {
                "model": self._model,
                "content": {"parts": [{"text": t}]},
                "outputDimensionality": self._dimensions,
            }
            if task_type:
                req_item["taskType"] = task_type
            requests_payload.append(req_item)

        payload = {"requests": requests_payload}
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
                # Acquire per-attempt rate-limit quota BEFORE issuing each HTTP request (initial + retries).
                try:
                    await self._acquire_rate_limit()
                except EmbeddingError as rl_exc:
                    last_error = rl_exc
                    last_status_code = rl_exc.status_code
                    break

                api_key = await self._key_pool.acquire(exclude=tried_keys)
                tried_keys.add(api_key)
                last_key_masked = _mask_key(api_key)
                url = f"{_GEMINI_API_BASE}/{self._model}:batchEmbedContents"
                headers = {"x-goog-api-key": api_key}
                self._total_requests += 1
                self._last_batch_attempts = attempt
                if attempt > 1:
                    self._total_retries += 1

                retry_delay_s = 0.0
                try:
                    response = await client.post(url, json=payload, headers=headers)

                    if response.status_code == 200:
                        data = response.json()
                        embeddings_raw = data.get("embeddings", [])
                        if not isinstance(embeddings_raw, list) or len(embeddings_raw) != len(texts):
                            self._total_failures += 1
                            if is_probe:
                                self._circuit_breaker.release_probe()
                            reason = (
                                f"Gemini returned {len(embeddings_raw) if isinstance(embeddings_raw, list) else 'invalid'} "
                                f"embeddings for {len(texts)} texts."
                            )
                            logger.error(
                                "gemini_embedding_failed",
                                extra=self._log_payload(
                                    attempt=attempt,
                                    max_attempts=max_attempts,
                                    batch_size=batch_size,
                                    retry_delay_s=0.0,
                                    status_code=200,
                                    key_masked=last_key_masked,
                                    circuit_state=self._circuit_breaker.state.value,
                                    final_failure_reason=reason,
                                ),
                            )
                            raise EmbeddingError(reason, provider=self.provider_name)
                        self._circuit_breaker.record_success()
                        return [item["values"] for item in embeddings_raw]

                    last_status_code = response.status_code

                    if response.status_code == 429:
                        self._total_rate_limit_hits += 1
                        retry_after = _parse_retry_after(getattr(response, "headers", None))
                        if retry_after is None:
                            parsed_ra = parse_retry_after(getattr(response, "headers", None), default=0.0)
                            retry_after = parsed_ra if parsed_ra > 0 else None
                        last_error = RateLimitError(
                            "Gemini embedding rate limit exceeded.",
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
                                "gemini_embedding_rate_limit_rotating_key",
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
                                "gemini_embedding_retry",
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
                        err_msg = f"Gemini authentication failed (HTTP {response.status_code}): {_redact_key(str(response.text)[:200], api_key)}"
                        last_error = AuthenticationError(
                            err_msg,
                            status_code=response.status_code,
                            provider=self.provider_name,
                        )
                        if attempt < max_attempts and self._key_pool.has_untried_healthy_key(tried_keys):
                            logger.warning(
                                "gemini_embedding_retry",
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
                            "gemini_embedding_failed",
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
                        last_error = ProviderUnavailableError(
                            f"Gemini embedding temporary failure (HTTP {response.status_code}): {_redact_key(str(response.text)[:200], api_key)}",
                            status_code=response.status_code,
                            provider=self.provider_name,
                        )
                    else:
                        self._total_failures += 1
                        if is_probe:
                            self._circuit_breaker.release_probe()
                        err_msg = f"Gemini {response.status_code} Bad Request: {_redact_key(str(response.text)[:200], api_key)}"
                        logger.error(
                            "gemini_embedding_failed",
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
                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    safe_err = _redact_key(str(exc), api_key)
                    last_status_code = 503
                    last_error = ProviderUnavailableError(
                        f"Gemini network or timeout error: {safe_err}",
                        provider=self.provider_name,
                    )

                if attempt < max_attempts:
                    retry_delay_s = self._compute_retry_delay(
                        attempt=attempt,
                        retry_after=None,
                        job_deadline=job_deadline,
                    )
                    logger.warning(
                        "gemini_embedding_retry",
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
                f"Gemini embedding unavailable after {max_attempts} attempts.",
                provider=self.provider_name,
            )
            new_state = self._circuit_breaker.record_failure()
            self._total_failures += 1
            logger.error(
                "gemini_embedding_failed",
                extra=self._log_payload(
                    attempt=last_attempt,
                    max_attempts=max_attempts,
                    batch_size=batch_size,
                    retry_delay_s=0.0,
                    status_code=last_status_code or final_error.status_code,
                    key_masked=last_key_masked,
                    circuit_state=new_state.value,
                    final_failure_reason=str(final_error),
                ),
            )
            raise final_error
        except asyncio.CancelledError:
            if is_probe:
                self._circuit_breaker.release_probe()
            raise

    async def aclose(self) -> None:
        """Release underlying HTTP client if locally owned."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
