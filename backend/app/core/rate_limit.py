"""Per-route rate limiting backed by Redis.
Owner: Sukun — W1, Day 6 (API Security) / Extended by Yug — W2 & W3

Limits:
    /auth/github/callback                      10 req/min per IP
    /auth/github/login                         20 req/min per IP
    /auth/refresh                              20 req/min per IP
    /auth/dev-login                            10 req/min per IP
    /auth/users[/...] (admin user management)  30 req/min per user
    /github/webhook                           120 req/min per IP
    /events (SSE subscribe)                    30 req/min per IP
    /repositories/:id/search                   30 req/min per user
    /repositories/:id/sync                      5 req/min per user
    /repositories/:id/chat[/stream]            30 req/min per user (shared bucket)
    /repositories/:id/explain                  20 req/min per user
    /repositories/:id/detect-bugs              20 req/min per user
    /repositories/:id/generate-tests           20 req/min per user
    /repositories/:id/review                   20 req/min per user
    /repositories/:id/source/agent-branch      20 req/min per user
    /repositories/:id/source/commit            20 req/min per user
    /repositories/:id/source/pr-metadata       20 req/min per user
    /repositories/:id/issues                   20 req/min per user
    /repositories/:id/issues/import            20 req/min per user
    /tasks                                     30 req/min per user
    /tasks/:id/plan                            15 req/min per user
    /tasks/:id/(execute|tests|repair|verify|branch|commit|push|authorize-publication|create-pr|publish|checkpoints|recover|run-workflow) 20 req/min per user
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import get_settings
from app.core.errors import error_response
from app.core import redis as redis_module

logger = logging.getLogger(__name__)

RATE_LIMITED = "RATE_LIMITED"


@dataclass(frozen=True)
class RateLimitRule:
    name: str
    methods: frozenset[str]
    path_pattern: re.Pattern[str]
    limit: int
    window_seconds: int
    per: Literal["ip", "user"]


def _rules(prefix: str) -> tuple[RateLimitRule, ...]:
    p = re.escape(prefix)
    return (
        RateLimitRule("auth_callback", frozenset({"GET", "POST"}),
                      re.compile(rf"^{p}/auth/github/callback/?$"), 10, 60, "ip"),
        RateLimitRule("auth_login", frozenset({"GET"}),
                      re.compile(rf"^{p}/auth/github/login/?$"), 20, 60, "ip"),
        RateLimitRule("auth_refresh", frozenset({"POST"}),
                      re.compile(rf"^{p}/auth/refresh/?$"), 20, 60, "ip"),
        RateLimitRule("auth_dev_login", frozenset({"POST"}),
                      re.compile(rf"^{p}/auth/dev-login/?$"), 10, 60, "ip"),
        RateLimitRule("auth_admin_users", frozenset({"GET", "PATCH"}),
                      re.compile(rf"^{p}/auth/users(?:/.*)?$"), 30, 60, "user"),
        RateLimitRule("github_webhook", frozenset({"POST"}),
                      re.compile(rf"^{p}/github/webhook/?$"), 120, 60, "ip"),
        RateLimitRule("events_sse", frozenset({"GET"}),
                      re.compile(rf"^{p}/events/?$"), 30, 60, "ip"),
        RateLimitRule("repo_search", frozenset({"POST"}),
                      re.compile(rf"^{p}/repositories/[^/]+/search/?$"), 30, 60, "user"),
        RateLimitRule("repo_sync", frozenset({"POST"}),
                      re.compile(rf"^{p}/repositories/[^/]+/sync/?$"), 5, 60, "user"),
        RateLimitRule("repo_branch_switch", frozenset({"PATCH"}),
                      re.compile(rf"^{p}/repositories/[^/]+/branch/?$"), 5, 60, "user"),
        RateLimitRule("repo_chat", frozenset({"POST"}),
                      # Covers the streaming variant (/chat/stream) too — same LLM cost per request.
                      re.compile(rf"^{p}/repositories/[^/]+/chat(?:/stream)?/?$"), 30, 60, "user"),
        RateLimitRule("repo_explain", frozenset({"POST"}),
                      re.compile(rf"^{p}/repositories/[^/]+/explain(?:/stream)?/?$"), 20, 60, "user"),
        RateLimitRule("repo_detect_bugs", frozenset({"POST"}),
                      re.compile(rf"^{p}/repositories/[^/]+/detect-bugs(?:/stream)?/?$"), 20, 60, "user"),
        RateLimitRule("repo_generate_tests", frozenset({"POST"}),
                      re.compile(rf"^{p}/repositories/[^/]+/generate-tests(?:/stream)?/?$"), 20, 60, "user"),
        RateLimitRule("repo_review", frozenset({"POST", "PATCH"}),
                      re.compile(rf"^{p}/repositories/[^/]+/review(?:/stream|/publish|/settings)?/?$"), 20, 60, "user"),
        RateLimitRule("repo_analysis_export", frozenset({"GET"}),
                      re.compile(rf"^{p}/repositories/[^/]+/analysis-runs/export/?$"), 15, 60, "user"),
        RateLimitRule("analysis_feedback", frozenset({"POST"}),
                      re.compile(rf"^{p}/analysis-runs/[^/]+/findings/[^/]+/feedback/?$"), 30, 60, "user"),
        RateLimitRule("repo_memories", frozenset({"GET", "POST", "PATCH", "DELETE"}),
                      re.compile(rf"^{p}/repositories/[^/]+/memories(?:/.*)?$"), 30, 60, "user"),
        RateLimitRule("repo_source", frozenset({"GET", "POST"}),
                      re.compile(rf"^{p}/repositories/[^/]+/source(?:/.*)?$"), 30, 60, "user"),
        RateLimitRule("repo_issues", frozenset({"POST"}),
                      re.compile(rf"^{p}/repositories/[^/]+/issues(?:/import)?/?$"), 20, 60, "user"),
        RateLimitRule("tasks_create", frozenset({"POST"}),
                      re.compile(rf"^{p}/tasks/?$"), 30, 60, "user"),
        RateLimitRule("task_plan", frozenset({"POST"}),
                      re.compile(rf"^{p}/tasks/[^/]+/plan/?$"), 15, 60, "user"),
        RateLimitRule(
            "task_execute",
            frozenset({"POST"}),
            re.compile(
                rf"^{p}/tasks/[^/]+/(?:execute|tests|repair|verify|branch|commit|push|authorize-publication|create-pr|publish|checkpoints|recover|run-workflow|tools/[^/]+|tool-approvals(?:/.*)?|mcp/elicitations(?:/.*)?)/?$"
            ),
            20,
            60,
            "user",
        ),
        RateLimitRule(
            "repo_bug_investigations",
            frozenset({"POST"}),
            re.compile(rf"^{p}/repositories/[^/]+/bug-investigations/?$"),
            6,
            60,
            "user",
        ),
        RateLimitRule(
            "bug_investigation_actions",
            frozenset({"POST"}),
            re.compile(rf"^{p}/bug-investigations/[^/]+/(?:cancel|resume|hypotheses/[^/]+/feedback)/?$"),
            20,
            60,
            "user",
        ),
        RateLimitRule(
            "bug_investigation_reads",
            frozenset({"GET"}),
            re.compile(
                rf"^{p}/(?:repositories/[^/]+/bug-investigations|bug-investigations/[^/]+(?:/result|/hypotheses/[^/]+/evidence)?)/?$"
            ),
            120,
            60,
            "user",
        ),
    )


class RateLimitStore(Protocol):
    def hit(self, key: str, window_seconds: int) -> int:
        """Increment ``key`` and return the new count within the window."""


class RedisRateLimitStore:
    def __init__(self, redis: object) -> None:
        self.redis = redis

    def hit(self, key: str, window_seconds: int) -> int:
        pipe = self.redis.pipeline()
        pipe.incr(key)
        try:
            pipe.expire(key, window_seconds + 5, nx=True)
        except TypeError:
            pipe.expire(key, window_seconds + 5)
        count, _ = pipe.execute()
        return int(count)


class AsyncRedisRateLimitStore:
    """Async Redis rate-limit counter avoiding asyncio.to_thread hops per request."""

    def __init__(self, redis: object) -> None:
        self.redis = redis

    async def hit(self, key: str, window_seconds: int) -> int:
        pipe = self.redis.pipeline()
        pipe.incr(key)
        try:
            pipe.expire(key, window_seconds + 5, nx=True)
        except TypeError:
            pipe.expire(key, window_seconds + 5)
        count, _ = await pipe.execute()
        return int(count)


class InMemoryRateLimitStore:
    """Single-process store for tests and local runs without Redis."""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}

    def hit(self, key: str, window_seconds: int) -> int:
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]


class BoundedInMemoryRateLimitStore:
    """Thread-safe bounded in-memory rate limit store for AI endpoint fallback during Redis outages (B-04)."""

    def __init__(self, max_keys: int = 10_000) -> None:
        self._counts: dict[str, tuple[int, float]] = {}  # key -> (count, expires_at)
        self._max_keys = max_keys

    def hit(self, key: str, window_seconds: int) -> int:
        now = time.time()
        if len(self._counts) >= self._max_keys:
            self._prune(now)

        entry = self._counts.get(key)
        if entry is None or now >= entry[1]:
            new_count = 1
            expires_at = now + window_seconds + 5
            self._counts[key] = (new_count, expires_at)
            return new_count

        new_count = entry[0] + 1
        self._counts[key] = (new_count, entry[1])
        return new_count

    def _prune(self, now: float) -> None:
        expired = [k for k, (_, exp) in self._counts.items() if now >= exp]
        for k in expired:
            self._counts.pop(k, None)
        if len(self._counts) >= self._max_keys:
            oldest = list(self._counts.keys())[: self._max_keys // 4]
            for k in oldest:
                self._counts.pop(k, None)

    def reset(self) -> None:
        self._counts.clear()


AI_EXPENSIVE_RULES: frozenset[str] = frozenset({
    "repo_chat",
    "repo_explain",
    "repo_detect_bugs",
    "repo_generate_tests",
    "repo_review",
    "task_plan",
})

# Rules that must stay throttled when Redis is unavailable: expensive AI endpoints plus the
# authentication endpoints (brute force / token abuse). All other rules fail open to keep the
# API available during a Redis outage.
FAIL_SAFE_FALLBACK_RULES: frozenset[str] = AI_EXPENSIVE_RULES | frozenset({
    "auth_callback",
    "auth_login",
    "auth_refresh",
    "auth_dev_login",
})

# Per-process fallback counters used only while Redis is unavailable (name kept for compatibility).
_fallback_ai_store = BoundedInMemoryRateLimitStore()


def get_rate_limit_store() -> RateLimitStore:
    """Return the store used by the middleware. Tests monkeypatch this."""
    return RedisRateLimitStore(redis_module.get_redis())


_DEFAULT_GET_RATE_LIMIT_STORE = get_rate_limit_store


def client_ip(request: Request) -> str:
    """The caller's IP. X-Forwarded-For is trusted only behind a known proxy."""
    if get_settings().trust_proxy_headers:
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class RateLimitMiddleware:
    """Pure ASGI rate-limiting middleware backed directly by async Redis."""

    def __init__(self, app: ASGIApp, api_prefix: str = "/api/v1") -> None:
        self.app = app
        self.rules = _rules(api_prefix)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if not get_settings().rate_limit_enabled:
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        rule = self._match(request)
        if rule is None:
            await self.app(scope, receive, send)
            return

        if rule.per == "user":
            user_id = getattr(request.state, "user_id", None)
            if not user_id:
                await self.app(scope, receive, send)
                return
            identity = f"user:{user_id}"
        else:
            identity = f"ip:{client_ip(request)}"

        now = time.time()
        window = int(now // rule.window_seconds)
        key = f"ratelimit:{rule.name}:{identity}:{window}"

        is_ai_rule = rule.name in AI_EXPENSIVE_RULES
        uses_fallback = rule.name in FAIL_SAFE_FALLBACK_RULES
        redis_failed = False

        try:
            if get_rate_limit_store is _DEFAULT_GET_RATE_LIMIT_STORE:
                async_redis = await redis_module.get_redis_async()
                store: Any = AsyncRedisRateLimitStore(async_redis)
                count = await asyncio.wait_for(store.hit(key, rule.window_seconds), timeout=2.0)
            else:
                store = get_rate_limit_store()
                hit_fn = getattr(store, "hit", None)
                if hit_fn is None:
                    count = 1
                elif inspect.iscoroutinefunction(hit_fn):
                    count = await asyncio.wait_for(hit_fn(key, rule.window_seconds), timeout=2.0)
                else:
                    res = await asyncio.wait_for(
                        asyncio.to_thread(hit_fn, key, rule.window_seconds),
                        timeout=2.0,
                    )
                    if inspect.isawaitable(res):
                        count = await asyncio.wait_for(res, timeout=2.0)
                    else:
                        count = int(res)
        except Exception as exc:  # noqa: BLE001
            redis_failed = True
            logger.warning(
                "rate_limit_store_unavailable",
                extra={
                    "rule": rule.name,
                    "identity": identity,
                    "is_ai_rule": is_ai_rule,
                    "fallback_active": uses_fallback,
                    "error": str(exc),
                },
            )
            if uses_fallback:
                count = _fallback_ai_store.hit(key, rule.window_seconds)
            else:
                await self.app(scope, receive, send)
                return

        remaining = max(0, rule.limit - count)
        reset_in = max(1, int((window + 1) * rule.window_seconds - now))

        if count > rule.limit:
            logger.warning(
                "rate_limit_exceeded",
                extra={
                    "rule": rule.name,
                    "identity": identity,
                    "redis_failed": redis_failed,
                    "fallback_active": uses_fallback and redis_failed,
                },
            )
            response = error_response(
                429,
                RATE_LIMITED,
                f"Too many requests. Try again in {reset_in} seconds.",
                retryable=True,
            )
            response.headers["Retry-After"] = str(reset_in)
            response.headers["X-RateLimit-Limit"] = str(rule.limit)
            response.headers["X-RateLimit-Remaining"] = str(remaining)
            response.headers["X-RateLimit-Reset"] = str(reset_in)
            if redis_failed and uses_fallback:
                response.headers["X-RateLimit-Fallback"] = "local-in-memory"
            await response(scope, receive, send)
            return

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-RateLimit-Limit"] = str(rule.limit)
                headers["X-RateLimit-Remaining"] = str(remaining)
                headers["X-RateLimit-Reset"] = str(reset_in)
                if redis_failed and uses_fallback:
                    headers["X-RateLimit-Fallback"] = "local-in-memory"
            await send(message)

        await self.app(scope, receive, send_wrapper)

    def _match(self, request: Request) -> RateLimitRule | None:
        path = request.url.path
        for rule in self.rules:
            if request.method in rule.methods and rule.path_pattern.match(path):
                return rule
        return None
