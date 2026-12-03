"""SEC-04: rate limits cover auth, webhook, search and SSE routes; auth limits survive Redis outages."""

from __future__ import annotations

from uuid import uuid4

import pytest
from app.core import rate_limit
from app.core.config import get_settings
from app.core.rate_limit import InMemoryRateLimitStore, _rules

_FIXED_TIME = 1_700_000_030.0  # mid-window, so the per-minute key never rolls over during a test


@pytest.fixture(autouse=True)
def limiter_store(monkeypatch: pytest.MonkeyPatch) -> InMemoryRateLimitStore:
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    get_settings.cache_clear()
    monkeypatch.setattr(rate_limit.time, "time", lambda: _FIXED_TIME)
    store = InMemoryRateLimitStore()
    monkeypatch.setattr(rate_limit, "get_rate_limit_store", lambda: store)
    rate_limit._fallback_ai_store.reset()
    yield store
    rate_limit._fallback_ai_store.reset()


class _BrokenStore:
    def hit(self, key: str, window_seconds: int) -> int:
        raise ConnectionError("redis down")


def _rule_for(method: str, path: str) -> str | None:
    for rule in _rules("/api/v1"):
        if method in rule.methods and rule.path_pattern.match(path):
            return rule.name
    return None


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/api/v1/auth/github/login", "auth_login"),
        ("POST", "/api/v1/auth/refresh", "auth_refresh"),
        ("POST", "/api/v1/auth/dev-login", "auth_dev_login"),
        ("GET", "/api/v1/auth/users", "auth_admin_users"),
        ("PATCH", "/api/v1/auth/users/123/role", "auth_admin_users"),
        ("POST", "/api/v1/github/webhook", "github_webhook"),
        ("GET", "/api/v1/events", "events_sse"),
        ("POST", "/api/v1/repositories/abc/search", "repo_search"),
    ],
)
def test_sec04_new_routes_are_covered(method: str, path: str, expected: str) -> None:
    assert _rule_for(method, path) == expected


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/health"),
        ("GET", "/health/ready"),
        ("GET", "/api/v1/health/ready"),
        ("GET", "/api/v1/github/events"),  # webhook event log, not the SSE stream
        ("GET", "/api/v1/events/extra"),
        ("GET", "/api/v1/auth/me"),
        ("POST", "/api/v1/auth/logout"),
        ("GET", "/api/v1/repositories/abc/search"),  # wrong method
        ("POST", "/api/v1/repositories/abc/search/more"),
    ],
)
def test_sec04_patterns_are_anchored(method: str, path: str) -> None:
    assert _rule_for(method, path) is None


def test_sec04_refresh_allows_20_per_ip_then_429(client) -> None:
    for i in range(20):
        res = client.post("/api/v1/auth/refresh")
        assert res.status_code != 429, f"request {i + 1} was rate limited too early"
    res = client.post("/api/v1/auth/refresh")
    assert res.status_code == 429
    assert res.json()["error"]["code"] == "RATE_LIMITED"
    assert res.headers["X-RateLimit-Limit"] == "20"
    assert res.headers["X-RateLimit-Remaining"] == "0"
    assert 1 <= int(res.headers["Retry-After"]) <= 60


def test_sec04_search_allows_30_per_user_then_429(client, auth_headers) -> None:
    url = f"/api/v1/repositories/{uuid4()}/search"
    body = {"query": "auth"}
    for i in range(30):
        res = client.post(url, json=body, headers=auth_headers)
        assert res.status_code != 429, f"request {i + 1} was rate limited too early"
    res = client.post(url, json=body, headers=auth_headers)
    assert res.status_code == 429


def test_sec04_auth_callback_stays_limited_when_redis_is_down(client, monkeypatch) -> None:
    monkeypatch.setattr(rate_limit, "get_rate_limit_store", lambda: _BrokenStore())
    url = "/api/v1/auth/github/callback?code=abc&state=xyz"
    for i in range(10):
        res = client.get(url)
        assert res.status_code != 429, f"request {i + 1} was rate limited too early"
    res = client.get(url)
    assert res.status_code == 429
    assert res.headers.get("X-RateLimit-Fallback") == "local-in-memory"


def test_sec04_refresh_stays_limited_when_redis_is_down(client, monkeypatch) -> None:
    monkeypatch.setattr(rate_limit, "get_rate_limit_store", lambda: _BrokenStore())
    for _ in range(20):
        client.post("/api/v1/auth/refresh")
    res = client.post("/api/v1/auth/refresh")
    assert res.status_code == 429
    assert res.headers.get("X-RateLimit-Fallback") == "local-in-memory"


def test_sec04_non_auth_rules_still_fail_open_when_redis_is_down(client, auth_headers, monkeypatch) -> None:
    """Search is not in the fail-safe set, so a Redis outage must not block it."""
    monkeypatch.setattr(rate_limit, "get_rate_limit_store", lambda: _BrokenStore())
    url = f"/api/v1/repositories/{uuid4()}/search"
    for _ in range(40):
        res = client.post(url, json={"query": "auth"}, headers=auth_headers)
        assert res.status_code != 429
        assert "X-RateLimit-Fallback" not in res.headers


def test_sec04_fail_safe_set_includes_ai_and_auth_rules() -> None:
    assert rate_limit.AI_EXPENSIVE_RULES <= rate_limit.FAIL_SAFE_FALLBACK_RULES
    assert {"auth_callback", "auth_login", "auth_refresh", "auth_dev_login"} <= rate_limit.FAIL_SAFE_FALLBACK_RULES
    defined = {rule.name for rule in _rules("/api/v1")}
    assert rate_limit.FAIL_SAFE_FALLBACK_RULES <= defined
