"""Redis-backed installation token manager for the GitHub App.

GitHub App installation tokens expire after **1 hour**.  This manager
caches valid tokens in Redis (TTL = 55 minutes) so that most token
look-ups are a simple cache read rather than a GitHub API round-trip.

Usage::

    manager = InstallationTokenManager(redis_client, settings)
    token = await manager.get_token(installation_id=12345678)
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

import httpx
import jwt  # PyJWT

from app.core.http_client import get_shared_http_client

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from app.core.config import Settings

logger = logging.getLogger(__name__)

# How long (in seconds) to keep a token cached.  GitHub tokens last 60
# minutes; we refresh 5 minutes early to avoid edge-case expirations.
_TOKEN_CACHE_TTL_SECONDS = 55 * 60  # 55 minutes

# Redis key template for cached tokens.
_CACHE_KEY = "gh_token:{installation_id}"

# GitHub App JWT lives for 10 minutes (GitHub maximum is 10 minutes).
_APP_JWT_EXPIRY_SECONDS = 600


class InstallationTokenManager:
    """Manages short-lived GitHub App installation access tokens.

    The manager handles:
    - Generating a signed GitHub App JWT from the App private key.
    - Exchanging the JWT for an installation token via GitHub's REST API.
    - Caching the token in Redis to minimize API calls.
    - Thread-safe token renewal on cache misses.

    Args:
        redis: An async Redis client instance.
        settings: Application settings (provides ``GITHUB_APP_ID`` and
                  ``GITHUB_APP_PRIVATE_KEY``).
    """

    def __init__(self, redis: "Redis | None", settings: "Settings") -> None:  # noqa: UP037
        self._redis = redis
        self._settings = settings
        self._flight_locks: dict[int, asyncio.Lock] = {}
        self._memory_cache: dict[int, tuple[str, float]] = {}

    async def _read_redis_token(self, cache_key: str) -> tuple[str | None, bool]:
        """Attempt Redis token read, returning (token, redis_healthy)."""
        if self._redis is None or not hasattr(self._redis, "get"):
            return None, False
        try:
            cached = await self._redis.get(cache_key)
        except Exception as exc:
            logger.debug("GitHub token Redis read failed for %s: %s", cache_key, exc)
            return None, False
        if not cached:
            return None, True
        return (cached.decode() if isinstance(cached, bytes) else str(cached)), True

    async def _write_redis_token(self, cache_key: str, token: str) -> None:
        if self._redis is None or not hasattr(self._redis, "set"):
            return
        try:
            await self._redis.set(cache_key, token, ex=_TOKEN_CACHE_TTL_SECONDS)
        except Exception as exc:
            logger.debug("GitHub token Redis write failed for %s: %s", cache_key, exc)

    def _get_memory_token(self, installation_id: int) -> str | None:
        entry = self._memory_cache.get(installation_id)
        if entry is None:
            return None
        token, expires_at = entry
        if time.monotonic() >= expires_at:
            self._memory_cache.pop(installation_id, None)
            return None
        return token

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def get_token(self, installation_id: int) -> str:
        """Return a valid installation access token with single-flight concurrency lock.

        Checks Redis first (with fail-open in-memory TTL fallback when Redis is
        unconfigured or unreachable). If missing or close to expiry, only one
        concurrent request mints a fresh token while others await the result.
        """
        cache_key = _CACHE_KEY.format(installation_id=installation_id)

        # --- Fast path: cache hit ---
        cached_token, redis_ok = await self._read_redis_token(cache_key)
        if cached_token:
            logger.debug("GitHub token cache HIT for installation %d", installation_id)
            return cached_token
        if not redis_ok:
            mem_token = self._get_memory_token(installation_id)
            if mem_token:
                logger.debug("GitHub token memory fallback HIT for installation %d", installation_id)
                return mem_token

        # --- Single-flight protection: lock per installation_id ---
        if installation_id not in self._flight_locks:
            self._flight_locks[installation_id] = asyncio.Lock()

        async with self._flight_locks[installation_id]:
            # Double-check cache inside lock in case another request minted it
            cached_token, redis_ok = await self._read_redis_token(cache_key)
            if cached_token:
                logger.debug("GitHub token cache HIT (after lock) for installation %d", installation_id)
                return cached_token
            if not redis_ok:
                mem_token = self._get_memory_token(installation_id)
                if mem_token:
                    logger.debug(
                        "GitHub token memory fallback HIT (after lock) for installation %d",
                        installation_id,
                    )
                    return mem_token

            # --- cache miss: mint a new token ---
            logger.info("GitHub token cache MISS for installation %d — minting new token", installation_id)
            token = await self._mint_token(installation_id)

            self._memory_cache[installation_id] = (token, time.monotonic() + _TOKEN_CACHE_TTL_SECONDS)
            await self._write_redis_token(cache_key, token)
            logger.debug("Cached GitHub token for installation %d (TTL=%ds)", installation_id, _TOKEN_CACHE_TTL_SECONDS)

            return token

    async def invalidate(self, installation_id: int) -> None:
        """Remove a cached token, forcing re-mint on the next call.

        Call this when a 401 response is received from the GitHub API.
        """
        self._memory_cache.pop(installation_id, None)
        cache_key = _CACHE_KEY.format(installation_id=installation_id)
        if self._redis is not None and hasattr(self._redis, "delete"):
            try:
                await self._redis.delete(cache_key)
            except Exception as exc:
                logger.debug("GitHub token Redis delete failed for %s: %s", cache_key, exc)
        logger.info("Invalidated cached GitHub token for installation %d", installation_id)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _build_app_jwt(self) -> str:
        """Sign and return a short-lived GitHub App JWT.

        The JWT is used to authenticate as the GitHub App itself (not as
        a specific installation).  It is only valid for 10 minutes.

        Returns:
            A signed JWT string.

        Raises:
            ValueError: If ``GITHUB_APP_ID`` or ``GITHUB_APP_PRIVATE_KEY``
                        are not set in settings.
        """
        app_id = self._settings.github_app_id
        private_key = self._settings.github_app_private_key

        if not app_id or not private_key:
            raise ValueError(
                "GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY must be set in environment variables."
            )

        now = int(time.time())
        payload = {
            "iat": now - 60,  # issued-at slightly in the past to account for clock skew
            "exp": now + _APP_JWT_EXPIRY_SECONDS,
            "iss": str(app_id),
        }

        # The private key may be stored with literal `\n` or surrounding quotes in env vars.
        pem_key = (
            private_key.strip()
            .strip('"')
            .strip("'")
            .replace("\\r\\n", "\n")
            .replace("\\n", "\n")
            .replace("\r\n", "\n")
            .strip()
        )

        token: str = jwt.encode(payload, pem_key, algorithm="RS256")
        return token

    async def _mint_token(self, installation_id: int) -> str:
        """Exchange a GitHub App JWT for an installation access token.

        Args:
            installation_id: GitHub's numeric installation ID.

        Returns:
            The installation access token string.

        Raises:
            httpx.HTTPStatusError: On non-2xx GitHub API responses.
        """
        app_jwt = self._build_app_jwt()
        url = f"https://api.github.com/app/installations/{installation_id}/access_tokens"
        headers = {
            "Authorization": f"Bearer {app_jwt}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

        client = get_shared_http_client()
        response = await client.post(url, headers=headers, timeout=15.0)
        response.raise_for_status()
        data = response.json()

        token: str = data["token"]
        logger.debug("Minted new installation token for installation %d", installation_id)
        return token
