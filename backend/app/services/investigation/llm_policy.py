"""LLM budget guard, per-provider circuit breaker, rate-limit backoff & result cache (§19.4)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import logging
import time
from typing import Any, Callable

from ai.llm.schemas import (
    LLMError,
    LLMRateLimitError,
    LLMRequest,
    LLMResponse,
    LLMTimeoutError,
    LLMUnavailableError,
)
from app.core.secret_redaction import redact

logger = logging.getLogger(__name__)

_PROMPT_VERSION = "inv-hyp-v1"
_CACHE_TTL_SECONDS = 7 * 24 * 3600


class BudgetExceededError(RuntimeError):
    """Raised only if a hard budget invariant was bypassed."""


@dataclass
class LLMResult:
    """Result envelope returned by `LLMBudgetGuard.call` (never raises on provider failure)."""

    status: str  # OK | DENIED_BUDGET | DENIED_POLICY | CIRCUIT_OPEN | FAILED
    response: LLMResponse | None = None
    reason: str | None = None
    cache_hit: bool = False
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: int = 0
    provider: str = ""


class ProviderCircuitBreaker:
    """Per-provider circuit breaker: CLOSED -> OPEN (5 failures) -> HALF_OPEN (after 120s)."""

    def __init__(
        self,
        provider: str,
        *,
        failure_threshold: int = 5,
        cooldown_seconds: float = 120.0,
        redis_client: Any = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.provider = provider
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self._redis = redis_client
        self._clock = clock
        self._state = "CLOSED"
        self._failures = 0
        self._opened_at: float | None = None
        self._half_open_probe = False

    def _redis_key(self) -> str:
        return f"llm:cb:{self.provider}"

    def _load_remote(self) -> None:
        if self._redis is None:
            return
        try:
            data = self._redis.hgetall(self._redis_key())
            if data:
                self._state = data.get("state", self._state)
                self._failures = int(data.get("failures", self._failures) or 0)
                oa = data.get("opened_at")
                self._opened_at = float(oa) if oa else None
        except Exception as exc:  # noqa: BLE001 - fallback to local state
            logger.debug("llm_cb_load_remote_failed", extra={"error": str(exc)})

    def _save_remote(self) -> None:
        if self._redis is None:
            return
        try:
            self._redis.hset(
                self._redis_key(),
                mapping={
                    "state": self._state,
                    "failures": str(self._failures),
                    "opened_at": str(self._opened_at or ""),
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("llm_cb_save_remote_failed", extra={"error": str(exc)})

    @property
    def state(self) -> str:
        self._load_remote()
        if (
            self._state == "OPEN"
            and self._opened_at is not None
            and (self._clock() - self._opened_at) >= self.cooldown_seconds
        ):
            return "HALF_OPEN"
        return self._state

    def allow_call(self) -> bool:
        st = self.state
        if st == "OPEN":
            return False
        if st == "HALF_OPEN":
            if self._half_open_probe:
                return False
            self._half_open_probe = True
        return True

    def record_success(self) -> None:
        self._state = "CLOSED"
        self._failures = 0
        self._opened_at = None
        self._half_open_probe = False
        self._save_remote()

    def record_failure(self) -> str:
        self._load_remote()
        self._failures += 1
        self._half_open_probe = False
        if self._state == "HALF_OPEN" or self._failures >= self.failure_threshold:
            self._state = "OPEN"
            self._opened_at = self._clock()
        self._save_remote()
        return self._state


class LLMBudgetGuard:
    """Centralizes policy, token cap, RPM cap, circuit breakers, 429 wait, and result cache."""

    def __init__(
        self,
        gateway: Any = None,
        *,
        breakers: dict[str, ProviderCircuitBreaker] | None = None,
        redis_client: Any = None,
        rpm_limit: int = 20,
        sleep_fn: Any = asyncio.sleep,
        cache: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._gateway = gateway
        self._redis = redis_client
        self._breakers: dict[str, ProviderCircuitBreaker] = breakers or {}
        self._rpm_limit = max(1, rpm_limit)
        self._sleep = sleep_fn
        self._local_cache: dict[str, dict[str, Any]] = cache if cache is not None else {}
        self._call_timestamps: list[float] = []

    def _breaker_for(self, provider: str) -> ProviderCircuitBreaker:
        key = provider or "default"
        if key not in self._breakers:
            self._breakers[key] = ProviderCircuitBreaker(key, redis_client=self._redis)
        return self._breakers[key]

    @staticmethod
    def make_cache_key(request: LLMRequest, *, prompt_version: str = _PROMPT_VERSION) -> str:
        normalized = json.dumps(
            {
                "pv": prompt_version,
                "model": request.model,
                "msgs": [{"role": m.role, "content": m.content} for m in request.messages],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest()

    def _get_cached(self, cache_key: str) -> LLMResponse | None:
        raw: dict[str, Any] | None = self._local_cache.get(cache_key)
        if raw is None and self._redis is not None:
            try:
                blob = self._redis.get(f"llm:cache:{cache_key}")
                if blob:
                    raw = json.loads(blob)
            except Exception:  # noqa: BLE001
                raw = None
        if isinstance(raw, dict):
            try:
                return LLMResponse.model_validate(raw)
            except Exception:  # noqa: BLE001
                return None
        return None

    def _set_cached(self, cache_key: str, resp: LLMResponse) -> None:
        data = resp.model_dump(mode="json")
        self._local_cache[cache_key] = data
        if self._redis is not None:
            try:
                self._redis.set(f"llm:cache:{cache_key}", json.dumps(data), ex=_CACHE_TTL_SECONDS)
            except Exception as exc:  # noqa: BLE001
                logger.debug("llm_cache_write_failed", extra={"error": str(exc)})

    def _provider_name(self) -> str:
        prov = getattr(self._gateway, "_provider", None) or getattr(self._gateway, "provider", None)
        return str(getattr(prov, "provider_name", None) or getattr(prov, "name", None) or "primary").lower()

    async def call(
        self,
        *,
        stage: str,
        request: LLMRequest,
        est_tokens: int,
        ctx: Any,
        prompt_version: str = _PROMPT_VERSION,
    ) -> LLMResult:
        """Execute LLM call under policy, budget, circuit-breaker, and cache constraints."""
        policy = getattr(ctx, "policy", None)
        ckpt = getattr(ctx, "checkpoint", None)
        if not getattr(policy, "llm_enabled", False):
            return LLMResult(status="DENIED_POLICY", reason="LLM disabled by investigation policy")

        token_budget = int(getattr(policy, "token_budget", 0) or 0)
        used = int(getattr(ckpt, "tokens_used", 0) or 0)
        if token_budget > 0 and (used + max(0, est_tokens)) > token_budget:
            return LLMResult(status="DENIED_BUDGET", reason=f"Token budget ({used}+{est_tokens}>{token_budget}) exhausted")

        cache_key = self.make_cache_key(request, prompt_version=prompt_version)
        cached = self._get_cached(cache_key)
        if cached is not None:
            self._record_audit(ctx, stage=stage, provider=cached.provider, model=cached.model, pv=prompt_version,
                               tokens_in=0, tokens_out=0, latency_ms=0, cache_hit=True, outcome="OK")
            return LLMResult(status="OK", response=cached, cache_hit=True, provider=cached.provider)

        if self._gateway is None:
            return LLMResult(status="FAILED", reason="No LLM gateway configured")

        provider = self._provider_name()
        breaker = self._breaker_for(provider)
        if not breaker.allow_call():
            return LLMResult(status="CIRCUIT_OPEN", reason=f"Circuit breaker open for {provider}", provider=provider)

        now = time.monotonic()
        self._call_timestamps = [ts for ts in self._call_timestamps if (now - ts) < 60.0]
        if len(self._call_timestamps) >= self._rpm_limit:
            return LLMResult(status="DENIED_BUDGET", reason=f"Client RPM cap ({self._rpm_limit}/min) reached")
        self._call_timestamps.append(now)

        t0 = time.perf_counter()
        last_err: str | None = None
        for attempt in range(2):
            try:
                resp = await self._gateway.generate(request)
                breaker.record_success()
                tin = int(getattr(resp, "input_tokens", 0) or getattr(getattr(resp, "usage", None), "input_tokens", 0) or 0)
                tout = int(getattr(resp, "output_tokens", 0) or getattr(getattr(resp, "usage", None), "output_tokens", 0) or 0)
                lat = int((time.perf_counter() - t0) * 1000)
                if ckpt is not None:
                    ckpt.tokens_used = int(ckpt.tokens_used or 0) + tin + tout
                    ckpt.llm_calls = int(ckpt.llm_calls or 0) + 1
                self._set_cached(cache_key, resp)
                prov_out = resp.provider or provider
                self._record_audit(ctx, stage=stage, provider=prov_out, model=resp.model,
                                   pv=prompt_version, tokens_in=tin, tokens_out=tout, latency_ms=lat,
                                   cache_hit=False, outcome="OK")
                return LLMResult(
                    status="OK",
                    response=resp,
                    tokens_in=tin,
                    tokens_out=tout,
                    latency_ms=lat,
                    provider=prov_out,
                )
            except LLMRateLimitError as exc:
                last_err = redact(str(exc))
                if attempt == 0:
                    wait_s = min(30.0, max(0.0, float(exc.retry_after or 2.0)))
                    await self._sleep(wait_s)
                    continue
                breaker.record_failure()
                break
            except (LLMTimeoutError, LLMUnavailableError, LLMError) as exc:
                last_err = redact(str(exc))
                new_state = breaker.record_failure()
                if new_state == "OPEN":
                    self._record_audit(ctx, stage=stage, provider=provider, model=request.model,
                                       pv=prompt_version, tokens_in=0, tokens_out=0,
                                       latency_ms=int((time.perf_counter() - t0) * 1000),
                                       cache_hit=False, outcome="CIRCUIT_OPEN")
                    return LLMResult(status="CIRCUIT_OPEN", reason=last_err, provider=provider)
                break
            except Exception as exc:  # noqa: BLE001
                last_err = redact(str(exc))
                breaker.record_failure()
                break

        self._record_audit(ctx, stage=stage, provider=provider, model=request.model,
                           pv=prompt_version, tokens_in=0, tokens_out=0,
                           latency_ms=int((time.perf_counter() - t0) * 1000),
                           cache_hit=False, outcome="FAILED")
        return LLMResult(status="FAILED", reason=last_err or "LLM call failed", provider=provider)

    @staticmethod
    def _record_audit(ctx: Any, **entry: Any) -> None:
        notes = getattr(ctx, "llm_call_records", None)
        if isinstance(notes, list):
            notes.append(entry)
