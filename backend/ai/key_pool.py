"""Distributed Redis-backed API key pool for LLM and embedding providers.

Coordinates round-robin key selection, per-key 429 cooldowns, and 401/403
invalid-key skipping across API servers and background workers while keeping
raw API keys out of Redis and logs.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from collections.abc import Collection, Sequence
from typing import Any

logger = logging.getLogger(__name__)

__all__ = ["RedisAPIKeyPool", "key_id_for", "parse_retry_after"]


def key_id_for(api_key: str) -> str:
    """Return a non-reversible short identifier for an API key."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]


def parse_retry_after(headers: Any, default: float = 60.0) -> float:
    """Safely parse a positive Retry-After duration in seconds from HTTP headers."""
    if headers is None or not hasattr(headers, "get"):
        return default
    raw_val = headers.get("Retry-After")
    if raw_val is None:
        raw_val = headers.get("retry-after")
    if raw_val is None or isinstance(raw_val, bool):
        return default
    if isinstance(raw_val, (int, float)):
        parsed = float(raw_val)
        return parsed if math.isfinite(parsed) and parsed > 0 else default
    if isinstance(raw_val, str):
        stripped = raw_val.strip()
        if not stripped:
            return default
        try:
            parsed = float(stripped)
        except ValueError:
            return default
        return parsed if math.isfinite(parsed) and parsed > 0 else default
    return default


class RedisAPIKeyPool:
    """Deep module managing distributed round-robin and health state for API keys."""

    def __init__(
        self,
        provider: str,
        api_keys: Sequence[str],
        redis: Any = None,
        *,
        redis_timeout_seconds: float = 1.0,
        local_sync_ttl_seconds: float = 5.0,
    ) -> None:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw_key in api_keys:
            if not isinstance(raw_key, str):
                continue
            stripped = raw_key.strip()
            if stripped and stripped not in seen:
                seen.add(stripped)
                cleaned.append(stripped)

        if not cleaned:
            raise ValueError(f"RedisAPIKeyPool for '{provider}' requires at least one non-empty API key.")

        self._provider = provider.strip() or "default"
        self._entries: tuple[tuple[str, str], ...] = tuple((k, key_id_for(k)) for k in cleaned)
        self._key_to_id: dict[str, str] = dict(self._entries)
        self._redis = redis
        self._redis_timeout_seconds = max(0.05, float(redis_timeout_seconds))
        self._local_sync_ttl_seconds = max(0.5, float(local_sync_ttl_seconds))

        self._local_rr: int = 0
        self._local_cooldowns: dict[str, float] = {}
        self._local_dead: dict[str, float] = {}

    @property
    def provider(self) -> str:
        return self._provider

    @property
    def api_keys(self) -> tuple[str, ...]:
        return tuple(k for k, _ in self._entries)

    @property
    def total_key_count(self) -> int:
        return len(self._entries)

    @property
    def healthy_key_count(self) -> int:
        now = time.monotonic()
        self._purge_expired(now)
        return sum(
            1
            for k, _ in self._entries
            if k not in self._local_dead and k not in self._local_cooldowns
        )

    def max_attempts(self, base_retries: int) -> int:
        """Scale retry attempts with configured key count, bounded at 8."""
        return max(1, max(int(base_retries), min(self.total_key_count, 8)))

    def has_untried_healthy_key(self, tried_keys: Collection[str]) -> bool:
        """Return True if at least one untried key is currently locally healthy."""
        now = time.monotonic()
        self._purge_expired(now)
        return any(
            k not in tried_keys and k not in self._local_dead and k not in self._local_cooldowns
            for k, _ in self._entries
        )

    def acquire_sync(self) -> str:
        """Synchronous round-robin selection using local health state."""
        now = time.monotonic()
        self._purge_expired(now)
        start_idx = self._next_local_index()
        return self._select_candidate(start_idx, exclude=())

    async def acquire(self, *, exclude: Collection[str] = ()) -> str:
        """Select the next healthy API key using shared Redis round-robin when available."""
        now = time.monotonic()
        self._purge_expired(now)

        start_idx = await self._next_index()
        await self._sync_health_from_redis(now)
        return self._select_candidate(start_idx, exclude=exclude)

    async def mark_rate_limited(self, api_key: str, cooldown_seconds: float = 60.0) -> None:
        """Mark a key as temporarily rate-limited locally and in Redis."""
        ttl_float = max(0.05, float(cooldown_seconds)) if math.isfinite(cooldown_seconds) else 60.0
        now = time.monotonic()
        self._local_cooldowns[api_key] = max(self._local_cooldowns.get(api_key, 0.0), now + ttl_float)

        key_id = self._key_to_id.get(api_key) or key_id_for(api_key)
        await self._redis_set_marker(
            self._cooldown_key(key_id),
            ttl_seconds=max(1, int(math.ceil(ttl_float))),
        )

    async def mark_invalid(self, api_key: str, ttl_seconds: int = 3600) -> None:
        """Mark a key as dead/unauthorized (401/403) locally and in Redis."""
        ttl_int = max(1, int(ttl_seconds))
        now = time.monotonic()
        self._local_dead[api_key] = max(self._local_dead.get(api_key, 0.0), now + float(ttl_int))

        key_id = self._key_to_id.get(api_key) or key_id_for(api_key)
        await self._redis_set_marker(self._dead_key(key_id), ttl_seconds=ttl_int)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _rr_key(self) -> str:
        return f"keypool:{self._provider}:rr"

    def _cooldown_key(self, key_id: str) -> str:
        return f"keypool:{self._provider}:cooldown:{key_id}"

    def _dead_key(self, key_id: str) -> str:
        return f"keypool:{self._provider}:dead:{key_id}"

    def _purge_expired(self, now: float) -> None:
        expired_cd = [k for k, exp in self._local_cooldowns.items() if now >= exp]
        for k in expired_cd:
            self._local_cooldowns.pop(k, None)
        expired_dead = [k for k, exp in self._local_dead.items() if now >= exp]
        for k in expired_dead:
            self._local_dead.pop(k, None)

    def _next_local_index(self) -> int:
        idx = self._local_rr % len(self._entries)
        self._local_rr += 1
        return idx

    async def _next_index(self) -> int:
        if self._redis is not None and hasattr(self._redis, "incr"):
            try:
                val = await asyncio.wait_for(
                    self._redis.incr(self._rr_key()),
                    timeout=self._redis_timeout_seconds,
                )
                return (int(val) - 1) % len(self._entries)
            except Exception as exc:
                logger.debug("keypool_redis_incr_fallback", extra={"provider": self._provider, "error": str(exc)})
        return self._next_local_index()

    async def _sync_health_from_redis(self, now: float) -> None:
        if self._redis is None:
            return
        # Skip Redis lookup if every key is already known locally unhealthy
        if all(
            k in self._local_dead or k in self._local_cooldowns
            for k, _ in self._entries
        ):
            return

        redis_keys: list[str] = []
        for _, key_id in self._entries:
            redis_keys.append(self._cooldown_key(key_id))
            redis_keys.append(self._dead_key(key_id))

        try:
            if hasattr(self._redis, "mget"):
                values = await asyncio.wait_for(
                    self._redis.mget(redis_keys),
                    timeout=self._redis_timeout_seconds,
                )
            elif hasattr(self._redis, "get"):
                values = await asyncio.wait_for(
                    asyncio.gather(*(self._redis.get(rk) for rk in redis_keys)),
                    timeout=self._redis_timeout_seconds,
                )
            else:
                return
        except Exception as exc:
            logger.debug("keypool_redis_sync_fallback", extra={"provider": self._provider, "error": str(exc)})
            return

        if not isinstance(values, (list, tuple)) or len(values) != len(redis_keys):
            return

        mirror_deadline = now + self._local_sync_ttl_seconds
        for idx, (api_key, _) in enumerate(self._entries):
            cd_val = values[2 * idx]
            dead_val = values[2 * idx + 1]
            if cd_val is not None:
                self._local_cooldowns[api_key] = max(self._local_cooldowns.get(api_key, 0.0), mirror_deadline)
            if dead_val is not None:
                self._local_dead[api_key] = max(self._local_dead.get(api_key, 0.0), mirror_deadline)

    async def _redis_set_marker(self, redis_key: str, *, ttl_seconds: int) -> None:
        if self._redis is None:
            return
        try:
            if hasattr(self._redis, "set"):
                await asyncio.wait_for(
                    self._redis.set(redis_key, "1", ex=ttl_seconds),
                    timeout=self._redis_timeout_seconds,
                )
            elif hasattr(self._redis, "setex"):
                await asyncio.wait_for(
                    self._redis.setex(redis_key, ttl_seconds, "1"),
                    timeout=self._redis_timeout_seconds,
                )
        except Exception as exc:
            logger.debug("keypool_redis_write_failed", extra={"provider": self._provider, "error": str(exc)})

    def _select_candidate(self, start_idx: int, *, exclude: Collection[str]) -> str:
        n = len(self._entries)
        # Pass 1: healthy and not excluded
        for offset in range(n):
            key = self._entries[(start_idx + offset) % n][0]
            if key not in exclude and key not in self._local_dead and key not in self._local_cooldowns:
                return key
        # Pass 2: not excluded and not dead (even if cooling down)
        for offset in range(n):
            key = self._entries[(start_idx + offset) % n][0]
            if key not in exclude and key not in self._local_dead:
                return key
        # Pass 3: not dead
        for offset in range(n):
            key = self._entries[(start_idx + offset) % n][0]
            if key not in self._local_dead:
                return key
        # Pass 4: not excluded
        for offset in range(n):
            key = self._entries[(start_idx + offset) % n][0]
            if key not in exclude:
                return key
        return self._entries[start_idx][0]
