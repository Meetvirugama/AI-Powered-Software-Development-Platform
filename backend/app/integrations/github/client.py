"""GitHub API client for authenticated repository operations.

This module provides low-level access to the GitHub REST API using
installation tokens (for GitHub App integrations) or personal access tokens.
It handles authentication, rate limiting, retries, and error mapping.

All methods raise ``GitHubAPIError`` on failure so callers can distinguish
between GitHub errors and application-level errors.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
import time
from typing import Any

import httpx

from app.core.config import get_settings
from app.core.http_client import get_shared_http_client
from app.core.secret_redaction import redact

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

GITHUB_API_BASE = "https://api.github.com"
MAX_FILE_SIZE_BYTES = 1_000_000  # 1 MB — GitHub API limit for contents endpoint
MAX_RETRIES = 2
REQUEST_TIMEOUT = 30.0
_INSTALLATION_TOKEN_TTL_SECONDS = 55 * 60  # 55 minutes (GitHub tokens expire at 60m)
_MAX_TOKEN_CACHE_ENTRIES = 512

# Single-flight in-memory cache for GitHub App installation tokens.
# Keyed by "{installation_id}:{app_id}:{key_fingerprint}".
_installation_token_cache: dict[str, tuple[str, float]] = {}
_installation_token_cache_lock = threading.Lock()
_installation_token_flight_locks: dict[tuple[str, int], asyncio.Lock] = {}


def _get_token_flight_lock(cache_key: str) -> asyncio.Lock:
    """Return a per-(cache_key, event_loop) asyncio.Lock for single-flight token minting."""
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        loop_id = 0
    lock_key = (cache_key, loop_id)
    with _installation_token_cache_lock:
        if len(_installation_token_flight_locks) > _MAX_TOKEN_CACHE_ENTRIES:
            _installation_token_flight_locks.clear()
        lock = _installation_token_flight_locks.get(lock_key)
        if lock is None:
            lock = asyncio.Lock()
            _installation_token_flight_locks[lock_key] = lock
        return lock


def _now_monotonic() -> float:
    return time.monotonic()


def _normalize_pem_key(raw_key: str) -> str:
    return (
        raw_key.strip()
        .strip('"')
        .strip("'")
        .replace("\\r\\n", "\n")
        .replace("\\n", "\n")
        .replace("\r\n", "\n")
        .strip()
    )


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class GitHubAPIError(Exception):
    """An error returned by the GitHub API or caused by a connectivity failure."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retryable: bool = False,
        rate_limited: bool = False,
    ) -> None:
        super().__init__(redact(message))
        self.status_code = status_code
        self.retryable = retryable
        self.rate_limited = rate_limited


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class GitHubClient:
    """Thin wrapper around the GitHub REST API.

    Parameters
    ----------
    token : str
        A GitHub access token (installation token or PAT).
    base_url : str, optional
        Override for GitHub Enterprise Server instances.
    """

    def __init__(self, token: str, *, base_url: str = GITHUB_API_BASE) -> None:
        self._token = token
        self._base_url = base_url.rstrip("/")
        self._headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    # ----- internal helpers ------------------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        accept: str | None = None,
        raw: bool = False,
        retry: bool = True,
    ) -> Any:
        """Execute an authenticated GitHub API request with bounded retries."""
        url = f"{self._base_url}{path}"
        headers = dict(self._headers)
        if accept:
            headers["Accept"] = accept

        max_attempts = (MAX_RETRIES + 1) if retry else 1
        last_exc: Exception | None = None
        for attempt in range(max_attempts):
            try:
                client = get_shared_http_client()
                response = await client.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json_body,
                    timeout=REQUEST_TIMEOUT,
                )

                if response.status_code == 403:
                    remaining = response.headers.get("x-ratelimit-remaining", "")
                    if remaining == "0":
                        if attempt < max_attempts - 1:
                            await asyncio.sleep(0.05 * (2 ** attempt))
                            continue
                        raise GitHubAPIError(
                            "GitHub API rate limit exceeded.",
                            status_code=403,
                            retryable=True,
                            rate_limited=True,
                        )

                if response.status_code == 429:
                    retry_after = response.headers.get("retry-after", "")
                    reset_time = response.headers.get("x-ratelimit-reset", "")
                    if attempt < max_attempts - 1:
                        await asyncio.sleep(0.05 * (2 ** attempt))
                        continue
                    raise GitHubAPIError(
                        f"GitHub API rate limit exceeded (HTTP 429). Retry-After: {retry_after or reset_time}s.",
                        status_code=429,
                        retryable=True,
                        rate_limited=True,
                    )

                if response.status_code == 404:
                    raise GitHubAPIError(
                        f"Resource not found: {path}",
                        status_code=404,
                    )

                if response.status_code == 410:
                    raise GitHubAPIError(
                        f"Resource permanently removed or disabled: {path}",
                        status_code=410,
                    )

                if response.status_code >= 500:
                    if attempt < max_attempts - 1:
                        logger.warning(
                            "GitHub API 5xx error (attempt %d/%d): HTTP %s",
                            attempt + 1,
                            max_attempts,
                            response.status_code,
                        )
                        await asyncio.sleep(0.05 * (2 ** attempt))
                        continue
                    raise GitHubAPIError(
                        f"GitHub server error ({response.status_code}).",
                        status_code=response.status_code,
                        retryable=True,
                    )

                response.raise_for_status()

                if raw:
                    return response.text

                return response.json()

            except GitHubAPIError:
                raise
            except httpx.HTTPStatusError as exc:
                last_exc = exc
                raise GitHubAPIError(
                    f"GitHub API error ({exc.response.status_code}): {redact(exc.response.text[:200])}",
                    status_code=exc.response.status_code,
                    retryable=exc.response.status_code >= 500,
                ) from exc
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < max_attempts - 1:
                    logger.warning(
                        "GitHub API request failed (attempt %d/%d): %s",
                        attempt + 1,
                        max_attempts,
                        redact(str(exc)),
                    )
                    continue
                raise GitHubAPIError(
                    f"GitHub API is unavailable: {redact(str(exc))}",
                    retryable=True,
                ) from exc

        raise GitHubAPIError(
            f"GitHub API request failed after {max_attempts} attempts.",
            retryable=True,
        ) from last_exc

    # ----- Repository content ----------------------------------------------

    async def get_file_content(
        self,
        owner: str,
        repo: str,
        path: str,
        *,
        ref: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve a single file from a repository via the contents API."""
        params: dict[str, str] = {}
        if ref:
            params["ref"] = ref
        return await self._request("GET", f"/repos/{owner}/{repo}/contents/{path}", params=params)

    async def get_file_tree(
        self,
        owner: str,
        repo: str,
        *,
        ref: str | None = None,
        recursive: bool = True,
    ) -> dict[str, Any]:
        """Retrieve the full tree for a repository."""
        tree_sha = ref or "HEAD"
        params: dict[str, str] = {}
        if recursive:
            params["recursive"] = "1"
        return await self._request("GET", f"/repos/{owner}/{repo}/git/trees/{tree_sha}", params=params)

    # ----- Commits ---------------------------------------------------------

    async def list_commits(
        self,
        owner: str,
        repo: str,
        *,
        sha: str | None = None,
        path: str | None = None,
        per_page: int = 30,
        page: int = 1,
    ) -> list[dict[str, Any]]:
        """List commits for a repository with optional filters."""
        params: dict[str, Any] = {"per_page": per_page, "page": page}
        if sha:
            params["sha"] = sha
        if path:
            params["path"] = path
        return await self._request("GET", f"/repos/{owner}/{repo}/commits", params=params)

    async def get_commit(
        self,
        owner: str,
        repo: str,
        sha: str,
    ) -> dict[str, Any]:
        """Get detailed information about a single commit including file changes."""
        return await self._request("GET", f"/repos/{owner}/{repo}/commits/{sha}")

    # ----- Pull requests ---------------------------------------------------

    async def list_pull_requests(
        self,
        owner: str,
        repo: str,
        *,
        state: str = "open",
        per_page: int = 30,
        page: int = 1,
        head: str | None = None,
        base: str | None = None,
    ) -> list[dict[str, Any]]:
        """List pull requests for a repository."""
        params: dict[str, Any] = {
            "state": state,
            "per_page": per_page,
            "page": page,
        }
        if head:
            params["head"] = head
        if base:
            params["base"] = base
        return await self._request("GET", f"/repos/{owner}/{repo}/pulls", params=params)

    async def get_pull_request(
        self,
        owner: str,
        repo: str,
        pr_number: int,
    ) -> dict[str, Any]:
        """Get metadata for a single pull request."""
        return await self._request("GET", f"/repos/{owner}/{repo}/pulls/{pr_number}")

    async def get_pull_request_files(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        *,
        per_page: int = 100,
        page: int = 1,
    ) -> list[dict[str, Any]]:
        """Get the list of files changed in a pull request."""
        params: dict[str, Any] = {"per_page": per_page, "page": page}
        return await self._request(
            "GET",
            f"/repos/{owner}/{repo}/pulls/{pr_number}/files",
            params=params,
        )

    async def create_pull_request(
        self,
        owner: str,
        repo: str,
        head: str,
        base: str,
        title: str,
        body: str,
        draft: bool = True,
    ) -> dict[str, Any]:
        """Create a pull request on GitHub (defaults to Draft PR)."""
        payload = {
            "title": title,
            "head": head,
            "base": base,
            "body": body,
            "draft": draft,
        }
        return await self._request("POST", f"/repos/{owner}/{repo}/pulls", json_body=payload)

    async def update_pull_request(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        body: str | None = None,
        title: str | None = None,
        state: str | None = None,
    ) -> dict[str, Any]:
        """Update an existing pull request on GitHub."""
        payload: dict[str, Any] = {}
        if body is not None:
            payload["body"] = body
        if title is not None:
            payload["title"] = title
        if state is not None:
            payload["state"] = state
        return await self._request("PATCH", f"/repos/{owner}/{repo}/pulls/{pr_number}", json_body=payload)

    async def create_pull_request_review(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        body: str,
        event: str = "COMMENT",
        comments: list[dict[str, Any]] | None = None,
        commit_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a review on a pull request with an overall comment and optional inline comments."""
        payload: dict[str, Any] = {"body": body, "event": event}
        if comments:
            payload["comments"] = comments
        if commit_id:
            payload["commit_id"] = commit_id
        return await self._request(
            "POST",
            f"/repos/{owner}/{repo}/pulls/{pr_number}/reviews",
            json_body=payload,
            retry=False,
        )

    async def list_pull_request_reviews(
        self,
        owner: str,
        repo: str,
        pr_number: int,
    ) -> list[dict[str, Any]]:
        """List reviews on a pull request."""
        res = await self._request("GET", f"/repos/{owner}/{repo}/pulls/{pr_number}/reviews")
        return res if isinstance(res, list) else []

    async def list_pull_request_review_comments(
        self,
        owner: str,
        repo: str,
        pr_number: int,
    ) -> list[dict[str, Any]]:
        """List review comments on a pull request."""
        res = await self._request("GET", f"/repos/{owner}/{repo}/pulls/{pr_number}/comments")
        return res if isinstance(res, list) else []

    # ----- Week 3 F31 & F-23: Issues ---------------------------------------

    async def create_issue(
        self,
        owner: str,
        repo: str,
        title: str,
        body: str = "",
        labels: list[str] | None = None,
        assignees: list[str] | None = None,
    ) -> dict[str, Any]:
        """Create a new GitHub issue in `owner/repo` (e.g. from AI code review finding F-23 or F31)."""
        payload: dict[str, Any] = {
            "title": redact(title.strip()),
            "body": redact(body or ""),
        }
        if labels:
            payload["labels"] = [redact(str(lbl).strip()) for lbl in labels if str(lbl).strip()]
        if assignees:
            payload["assignees"] = assignees
        return await self._request(
            "POST",
            f"/repos/{owner}/{repo}/issues",
            json_body=payload,
        )

    async def get_issue(
        self,
        owner: str,
        repo: str,
        issue_number: int,
    ) -> dict[str, Any]:
        """Get metadata and body for a single GitHub issue."""
        return await self._request(
            "GET",
            f"/repos/{owner}/{repo}/issues/{int(issue_number)}",
        )

    async def list_issues(
        self,
        owner: str,
        repo: str,
        *,
        state: str = "open",
        per_page: int = 30,
        page: int = 1,
    ) -> list[dict[str, Any]]:
        """List issues for a repository (excluding pull requests where callers filter)."""
        params: dict[str, Any] = {
            "state": state,
            "per_page": per_page,
            "page": page,
        }
        return await self._request(
            "GET",
            f"/repos/{owner}/{repo}/issues",
            params=params,
        )

    # ----- Git References and Branches ------------------------------------

    async def get_branch(
        self,
        owner: str,
        repo: str,
        branch: str,
    ) -> dict[str, Any]:
        """Get branch information including latest commit SHA."""
        return await self._request("GET", f"/repos/{owner}/{repo}/branches/{branch}")

    async def create_branch(
        self,
        owner: str,
        repo: str,
        branch_name: str,
        source_sha: str,
    ) -> dict[str, Any]:
        """Create a new Git branch pointing to source_sha."""
        ref_path = f"refs/heads/{branch_name.lstrip('/')}"
        payload = {"ref": ref_path, "sha": source_sha}
        return await self._request(
            "POST",
            f"/repos/{owner}/{repo}/git/refs",
            json_body=payload,
        )

    async def delete_branch(
        self,
        owner: str,
        repo: str,
        branch_name: str,
    ) -> None:
        """Delete a Git branch by deleting its ref."""
        clean_name = branch_name.removeprefix("refs/heads/")
        await self._request(
            "DELETE",
            f"/repos/{owner}/{repo}/git/refs/heads/{clean_name}",
        )

    async def get_ref(
        self,
        owner: str,
        repo: str,
        ref: str,
    ) -> dict[str, Any]:
        """Get a Git ref by path (e.g. 'heads/main' or 'heads/agent/task-123')."""
        clean_ref = ref.removeprefix("refs/")
        return await self._request("GET", f"/repos/{owner}/{repo}/git/ref/{clean_ref}")

    async def compare_commits(
        self,
        owner: str,
        repo: str,
        base: str,
        head: str,
    ) -> dict[str, Any]:
        """Compare two commits or branches: GET /repos/{owner}/{repo}/compare/{base}...{head}."""
        return await self._request("GET", f"/repos/{owner}/{repo}/compare/{base}...{head}")

    # ----- Installation token management -----------------------------------

    @staticmethod
    def clear_installation_token_cache(installation_id: str | None = None) -> None:
        """Clear cached installation tokens (all or for a specific installation_id)."""
        with _installation_token_cache_lock:
            if installation_id is None:
                _installation_token_cache.clear()
            else:
                prefix = f"{installation_id}:"
                for k in [key for key in _installation_token_cache if key.startswith(prefix)]:
                    _installation_token_cache.pop(k, None)

    @staticmethod
    def _get_cached_installation_token(cache_key: str) -> str | None:
        now_mono = _now_monotonic()
        with _installation_token_cache_lock:
            entry = _installation_token_cache.get(cache_key)
            if entry is None:
                return None
            token, expires_at = entry
            if now_mono >= expires_at:
                _installation_token_cache.pop(cache_key, None)
                return None
            return token

    @staticmethod
    def _store_cached_installation_token(cache_key: str, token: str) -> None:
        now_mono = _now_monotonic()
        expires_at = now_mono + _INSTALLATION_TOKEN_TTL_SECONDS
        with _installation_token_cache_lock:
            if cache_key not in _installation_token_cache and len(_installation_token_cache) >= _MAX_TOKEN_CACHE_ENTRIES:
                expired = [k for k, (_, exp) in _installation_token_cache.items() if now_mono >= exp]
                for k in expired:
                    _installation_token_cache.pop(k, None)
                while len(_installation_token_cache) >= _MAX_TOKEN_CACHE_ENTRIES:
                    oldest_key = next(iter(_installation_token_cache))
                    _installation_token_cache.pop(oldest_key, None)
            _installation_token_cache[cache_key] = (token, expires_at)

    @staticmethod
    async def get_installation_token(installation_id: str) -> str:
        """Exchange a GitHub App JWT for an installation access token with single-flight TTL caching."""
        t0 = time.perf_counter()
        settings = get_settings()
        if not settings.github_app_id or not settings.github_app_private_key:
            raise GitHubAPIError(
                "GitHub App credentials are not configured.",
                status_code=500,
            )

        pem_key = _normalize_pem_key(settings.github_app_private_key)
        key_fp = hashlib.sha256(pem_key.encode("utf-8")).hexdigest()[:16]
        cache_key = f"{installation_id}:{settings.github_app_id}:{key_fp}"
        redis_key = f"gh_token:{installation_id}:{settings.github_app_id}:{key_fp}"

        # Fast path: in-memory TTL cache hit
        cached_token = GitHubClient._get_cached_installation_token(cache_key)
        if cached_token is not None:
            logger.debug(
                "github_installation_token_resolved",
                extra={
                    "installation_id": str(installation_id),
                    "cache_hit": True,
                    "cache_tier": "memory",
                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                },
            )
            return cached_token

        flight_lock = _get_token_flight_lock(cache_key)
        async with flight_lock:
            # Double-check in-memory cache after acquiring single-flight lock
            cached_token = GitHubClient._get_cached_installation_token(cache_key)
            if cached_token is not None:
                logger.debug(
                    "github_installation_token_resolved",
                    extra={
                        "installation_id": str(installation_id),
                        "cache_hit": True,
                        "cache_tier": "memory",
                        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    },
                )
                return cached_token

            # Optional Redis cache lookup when configured (fail-open)
            redis_client = None
            if getattr(settings, "redis_url", None):
                try:
                    from app.core.redis import get_redis_async

                    redis_client = await asyncio.wait_for(get_redis_async(), timeout=0.25)
                    raw_cached = await asyncio.wait_for(redis_client.get(redis_key), timeout=0.25)
                    if raw_cached:
                        token_str = raw_cached.decode("utf-8") if isinstance(raw_cached, bytes) else str(raw_cached)
                        if token_str:
                            GitHubClient._store_cached_installation_token(cache_key, token_str)
                            logger.debug(
                                "github_installation_token_resolved",
                                extra={
                                    "installation_id": str(installation_id),
                                    "cache_hit": True,
                                    "cache_tier": "redis",
                                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                                },
                            )
                            return token_str
                except Exception:  # noqa: BLE001
                    redis_client = None

            import jwt

            now = int(time.time())
            payload = {
                "iat": now - 60,
                "exp": now + (10 * 60),
                "iss": str(settings.github_app_id),
            }
            app_jwt = jwt.encode(
                payload,
                pem_key,
                algorithm="RS256",
            )
            if isinstance(app_jwt, bytes):
                app_jwt = app_jwt.decode("utf-8")

            client = get_shared_http_client()
            try:
                response = await client.post(
                    f"{GITHUB_API_BASE}/app/installations/{installation_id}/access_tokens",
                    headers={
                        "Accept": "application/vnd.github+json",
                        "Authorization": f"Bearer {app_jwt}",
                        "X-GitHub-Api-Version": "2022-11-28",
                    },
                    timeout=REQUEST_TIMEOUT,
                )
            except httpx.HTTPError as exc:
                raise GitHubAPIError(
                    f"GitHub installation token request failed: {redact(str(exc))}",
                    status_code=502,
                    retryable=True,
                ) from exc

            if response.status_code != 201:
                raise GitHubAPIError(
                    f"Failed to obtain installation token: {redact(response.text[:200])}",
                    status_code=response.status_code,
                    retryable=response.status_code >= 500,
                )
            data = response.json()

            token = data.get("token")
            if not isinstance(token, str) or not token:
                raise GitHubAPIError(
                    "GitHub returned an invalid installation token.",
                    status_code=502,
                    retryable=True,
                )

            GitHubClient._store_cached_installation_token(cache_key, token)
            if redis_client is not None:
                try:
                    await asyncio.wait_for(
                        redis_client.set(redis_key, token, ex=_INSTALLATION_TOKEN_TTL_SECONDS),
                        timeout=0.25,
                    )
                except Exception as redis_exc:  # noqa: BLE001
                    logger.debug(
                        "github_installation_token_redis_cache_write_failed",
                        extra={"installation_id": str(installation_id), "error": str(redis_exc)},
                    )

            logger.info(
                "github_installation_token_resolved",
                extra={
                    "installation_id": str(installation_id),
                    "cache_hit": False,
                    "cache_tier": "mint",
                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                },
            )
            return token
