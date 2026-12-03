"""Comprehensive mutant-killing tests for Backend Batch 1 & 2 modules.

Targets:
- app.services.bug_validation_service
- scripts.seed_database
- app.core.rate_limit
- app.core.security
- app.core.auth
- scanner.walker
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.core import auth as core_auth
from app.core import rate_limit as rl_mod
from app.core.config import get_settings
from app.core.errors import APIError
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_access_token,
    decode_refresh_token,
)
from app.services.bug_validation_service import BugValidationService
from scanner.walker import (
    CATEGORY_BUILD,
    CATEGORY_CONFIG,
    CATEGORY_DOCS,
    CATEGORY_OTHER,
    CATEGORY_SOURCE,
    CATEGORY_TEST,
    FileWalker,
    _SKIP_MULTI_EXTENSIONS,
    _SKIP_SINGLE_EXTENSIONS,
    classify_file,
)
from scripts import seed_database as seed_mod


def _make_req(
    path: str = "/api/v1/tasks",
    method: str = "POST",
    headers: dict[str, str] | None = None,
    cookies: dict[str, str] | None = None,
    client_host: str = "10.0.0.5",
) -> Request:
    raw = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    if cookies:
        cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
        raw.append((b"cookie", cookie_str.encode("latin-1")))
    return Request({"type": "http", "method": method, "path": path, "headers": raw, "client": (client_host, 12345)})


# ---------------------------------------------------------------------------
# 1. app.services.bug_validation_service (kills all 5 surviving mutants)
# ---------------------------------------------------------------------------


def test_bug_validation_service_all_surviving_branches():
    svc = BugValidationService()

    # Default has_dependency_trace=False -> AI finding without trace is SUSPECTED (kills L58 False->True)
    ai_default = svc.validate_candidate(
        title="Minor logic bug",
        category="logic",
        evidence="x + 1",
        source_type="AI",
    )
    assert ai_default.evidence_level == "SUSPECTED"
    assert ai_default.confidence == "medium"

    # Exception category only AND unhandled title only both detect try/except guard (kills L76 or->and)
    exc_cat = svc.validate_candidate(
        title="crash on parse",
        category="exception_handling",
        evidence="int(x)",
        source_type="AI",
        guards=["try: int(x) except ValueError: pass"],
    )
    assert any("Enclosing try/except" in c for c in exc_cat.counterevidence)

    unhandled_title = svc.validate_candidate(
        title="Unhandled ValueError",
        category="logic",
        evidence="int(x)",
        source_type="AI",
        guards=["try: int(x) except ValueError: pass"],
    )
    assert any("Enclosing try/except" in c for c in unhandled_title.counterevidence)

    # associated_tests add informational note without creating counterevidence (D6 fix)
    with_file_only_test = svc.validate_candidate(
        title="Bug",
        category="logic",
        evidence="e",
        source_type="STATIC",
        associated_tests=[SimpleNamespace(test_symbol_name="", test_file_path="tests/test_fallback.py")],
    )
    assert with_file_only_test.counterevidence == []
    assert "1 related test(s) observed" in with_file_only_test.validation_notes

    # Reachability-independent category (secrets) on STATIC -> STRONG without dependency trace
    secret_static = svc.validate_candidate(
        title="Hardcoded API key",
        category="secrets",
        evidence="key = 'abc'",
        source_type="STATIC",
    )
    assert secret_static.evidence_level == "STRONG"
    assert secret_static.confidence == "high"

    # AST-NULL-001 is not refuted by bare `if x is None: return` guard without dominator CFG analysis
    ast_null = svc.validate_candidate(
        title="None deref",
        category="null",
        evidence="x.attr",
        source_type="STATIC",
        rule_id="AST-NULL-001",
        guards=["if x is None: return"],
    )
    assert ast_null.is_refuted is False

    # SQL category WITHOUT sanitizers must NOT be refuted (kills L111 and->or)
    sql_no_sanitizer = svc.validate_candidate(
        title="SQL query",
        category="sql_injection",
        evidence="f'SELECT {x}'",
        source_type="AI",
        sanitizers=[],
    )
    assert sql_no_sanitizer.is_refuted is False

    # AI + has_dependency_trace=True -> STRONG (medium confidence); OTHER + has_dependency_trace=True -> SUSPECTED (kills L131 and->or)
    ai_with_trace = svc.validate_candidate(
        title="Cross-file bug",
        category="logic",
        evidence="a -> b",
        source_type="AI",
        has_dependency_trace=True,
    )
    assert ai_with_trace.evidence_level == "STRONG"
    assert ai_with_trace.confidence == "medium"

    other_with_trace = svc.validate_candidate(
        title="Unknown source",
        category="logic",
        evidence="a -> b",
        source_type="OTHER",
        has_dependency_trace=True,
    )
    assert other_with_trace.evidence_level == "SUSPECTED"


# ---------------------------------------------------------------------------
# 2. scripts.seed_database (kills surviving mutants in compile & seed)
# ---------------------------------------------------------------------------


def test_seed_database_compilers_guards_and_execution(monkeypatch, tmp_path: Path):
    # SQLite dialect compilers return exact strings (kills L19, L25 return->None)
    assert seed_mod._compile_jsonb_sqlite(None, None) == "JSON"
    if hasattr(seed_mod, "_compile_vector_sqlite"):
        assert seed_mod._compile_vector_sqlite(None, None) == "TEXT"

    # Default args (force=False, i_understand=False) reject remote DB (kills L29 False->True)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@remote.example.com:5432/app")
    get_settings.cache_clear()
    try:
        with pytest.raises(SystemExit) as exc:
            seed_mod.seed()
        assert exc.value.code == 1
    finally:
        get_settings.cache_clear()

    # Local sqlite URL runs full seed against tmp fixtures dir & tmp sqlite DB (kills L33, L53, L109, L137)
    fake_backend = tmp_path / "backend"
    fake_scripts = fake_backend / "scripts"
    fake_fixtures = fake_backend / "tests" / "fixtures" / "python_sample"
    fake_scripts.mkdir(parents=True)
    fake_fixtures.mkdir(parents=True)
    (fake_fixtures / "sample.py").write_text("def hello():\n    return 42\n", encoding="utf-8")
    (fake_fixtures / "README.txt").write_text("ignore non-py", encoding="utf-8")

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'local.db'}")
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setattr(seed_mod, "__file__", str(fake_scripts / "seed_database.py"))
    get_settings.cache_clear()
    try:
        seed_mod.seed()
        db_file = fake_backend / "test.db"
        assert db_file.exists()
        import json as _json
        import sqlite3

        conn = sqlite3.connect(str(db_file))
        try:
            paths = [row[0] for row in conn.execute("SELECT path FROM repository_files").fetchall()]
            assert paths == ["sample.py"]
            embs = [row[0] for row in conn.execute("SELECT embedding FROM code_chunks").fetchall()]
            assert len(embs) == 1
            parsed_emb = _json.loads(embs[0]) if isinstance(embs[0], str) else embs[0]
            assert isinstance(parsed_emb, list) and len(parsed_emb) == 768
        finally:
            conn.close()
    finally:
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 3. app.core.rate_limit (kills all 15 surviving mutants)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rate_limit_redis_stores_prune_and_middleware_details(monkeypatch):
    # RateLimitRule is frozen (kills L45 frozen=True -> False)
    rule = rl_mod._rules("/api/v1")[0]
    with pytest.raises(Exception):
        rule.limit = 999  # type: ignore[misc]

    # Sync RedisRateLimitStore: expire(key, window + 5, nx=True) and TypeError fallback (kills L115)
    expire_calls = []

    class FakeSyncPipe:
        def __init__(self, raise_typeerror: bool = False):
            self.raise_typeerror = raise_typeerror

        def incr(self, key: str):
            pass

        def expire(self, key: str, ttl: int, **kwargs):
            if self.raise_typeerror and kwargs:
                raise TypeError("nx unsupported")
            expire_calls.append((key, ttl, kwargs))

        def execute(self):
            return (3, True)

    class FakeSyncRedis:
        def __init__(self, raise_typeerror: bool = False):
            self.raise_typeerror = raise_typeerror

        def pipeline(self):
            return FakeSyncPipe(self.raise_typeerror)

    s1 = rl_mod.RedisRateLimitStore(FakeSyncRedis(False))
    assert s1.hit("k", 60) == 3
    assert expire_calls[-1] == ("k", 65, {"nx": True})

    s2 = rl_mod.RedisRateLimitStore(FakeSyncRedis(True))
    assert s2.hit("k2", 60) == 3
    assert expire_calls[-1] == ("k2", 65, {})

    # AsyncRedisRateLimitStore: expire(key, window + 5, nx=True) and TypeError fallback + return int(count) (kills L132, L134, L136)
    async_expire_calls = []

    class FakeAsyncPipe:
        def __init__(self, raise_typeerror: bool = False):
            self.raise_typeerror = raise_typeerror

        def incr(self, key: str):
            pass

        def expire(self, key: str, ttl: int, **kwargs):
            if self.raise_typeerror and kwargs:
                raise TypeError("nx unsupported")
            async_expire_calls.append((key, ttl, kwargs))

        async def execute(self):
            return ("7", True)

    class FakeAsyncRedis:
        def __init__(self, raise_typeerror: bool = False):
            self.raise_typeerror = raise_typeerror

        def pipeline(self):
            return FakeAsyncPipe(self.raise_typeerror)

    as1 = rl_mod.AsyncRedisRateLimitStore(FakeAsyncRedis(False))
    assert await as1.hit("ak", 60) == 7
    assert async_expire_calls[-1] == ("ak", 65, {"nx": True})

    as2 = rl_mod.AsyncRedisRateLimitStore(FakeAsyncRedis(True))
    assert await as2.hit("ak2", 60) == 7
    assert async_expire_calls[-1] == ("ak2", 65, {})

    # BoundedInMemoryRateLimitStore._prune boundary now >= exp (kills L174 >= -> >)
    store = rl_mod.BoundedInMemoryRateLimitStore(max_keys=2)
    t = [100.0]
    monkeypatch.setattr("app.core.rate_limit.time.time", lambda: t[0])
    store.hit("k_exp", 10)  # expires at 115.0
    store.hit("k_live", 100)  # expires at 205.0
    t[0] = 115.0  # exact expiry boundary
    store.hit("k_new", 10)
    assert "k_exp" not in store._counts
    assert "k_live" in store._counts
    assert "k_new" in store._counts

    # get_rate_limit_store returns RedisRateLimitStore (kills L200 return->None)
    monkeypatch.setattr("app.core.rate_limit.redis_module.get_redis", lambda: FakeSyncRedis())
    assert isinstance(rl_mod.get_rate_limit_store(), rl_mod.RedisRateLimitStore)

    # Middleware: exact window math, reset_in math, and X-RateLimit-Fallback header (kills L247, L251, L292, L301, L325)
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    get_settings.cache_clear()
    try:
        mini_app = FastAPI()

        @mini_app.post("/api/v1/repositories/{repo_id}/chat")
        async def chat(repo_id: str):
            return {"ok": True}

        mini_app.add_middleware(rl_mod.RateLimitMiddleware, api_prefix="/api/v1")

        @mini_app.middleware("http")
        async def attach_user(request: Request, call_next):
            request.state.user_id = "u-rl"
            return await call_next(request)

        # Normal non-failed Redis: must NOT set X-RateLimit-Fallback, and reset_in matches (window+1)*60 - now
        seen_keys = []

        class OkStore:
            def hit(self, key: str, window_seconds: int) -> int:
                seen_keys.append(key)
                return 1

        monkeypatch.setattr("app.core.rate_limit.time.time", lambda: 125.0)  # window=2, reset_in=55
        monkeypatch.setattr("app.core.rate_limit.get_rate_limit_store", lambda: OkStore())
        client = TestClient(mini_app)
        resp_ok = client.post("/api/v1/repositories/r1/chat")
        assert resp_ok.status_code == 200
        assert seen_keys[-1] == "ratelimit:repo_chat:user:u-rl:2"
        assert resp_ok.headers["X-RateLimit-Reset"] == "55"
        assert "X-RateLimit-Fallback" not in resp_ok.headers

        # Redis failure on AI rule sets X-RateLimit-Fallback header on both 200 and 429
        rl_mod._fallback_ai_store.reset()

        class BoomStore:
            def hit(self, key: str, window_seconds: int) -> int:
                raise RuntimeError("down")

        monkeypatch.setattr("app.core.rate_limit.get_rate_limit_store", lambda: BoomStore())
        resp_fb = client.post("/api/v1/repositories/r1/chat")
        assert resp_fb.status_code == 200
        assert resp_fb.headers.get("X-RateLimit-Fallback") == "local-in-memory"
    finally:
        rl_mod._fallback_ai_store.reset()
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 4. app.core.security (kills surviving mutants in create/decode access & refresh)
# ---------------------------------------------------------------------------


def test_security_all_validation_and_config_guards(monkeypatch):
    secret = "super-strong-unit-test-secret-32chars!!"
    monkeypatch.setenv("JWT_SECRET", secret)
    monkeypatch.setenv("JWT_EXPIRE_MINUTES", "15")
    get_settings.cache_clear()
    try:
        settings = get_settings()

        # create_access_token: expire_minutes == 0 rejected, expire_minutes == 1 accepted (kills L34 boundary)
        monkeypatch.setattr("app.core.security.get_settings", lambda: SimpleNamespace(**{**settings.__dict__, "jwt_expire_minutes": 0}))
        with pytest.raises(APIError) as e0:
            create_access_token("u1")
        assert e0.value.status_code == 500

        monkeypatch.setattr("app.core.security.get_settings", lambda: SimpleNamespace(**{**settings.__dict__, "jwt_expire_minutes": 1}))
        tok1, ttl1 = create_access_token("u1")
        assert ttl1 == 60
        assert decode_access_token(tok1)["sub"] == "u1"

        # Missing secret / issuer / audience in create_refresh_token & decode_refresh_token (kills L147, L186)
        for field in ("jwt_secret", "jwt_issuer", "jwt_audience"):
            bad_cfg = SimpleNamespace(**{**settings.__dict__, field: ""})
            monkeypatch.setattr("app.core.security.get_settings", lambda cfg=bad_cfg: cfg)
            with pytest.raises(APIError) as exc_ca:
                create_access_token("u1")
            assert exc_ca.value.status_code == 500
            with pytest.raises(APIError) as exc_da:
                decode_access_token(tok1)
            assert exc_da.value.status_code == 500
            with pytest.raises(APIError) as exc_cr:
                create_refresh_token("u1")
            assert exc_cr.value.status_code == 500
            with pytest.raises(APIError) as exc_dr:
                decode_refresh_token(tok1)
            assert exc_dr.value.status_code == 500

        # Restore settings
        monkeypatch.setattr("app.core.security.get_settings", get_settings)

        # decode_access_token: non-string, empty, whitespace (kills L76)
        for bad_tok in ("", "   ", None, 123):
            with pytest.raises(APIError) as exc:
                decode_access_token(bad_tok)  # type: ignore[arg-type]
            assert exc.value.status_code == 401
            with pytest.raises(APIError) as exc_r:
                decode_refresh_token(bad_tok)  # type: ignore[arg-type]
            assert exc_r.value.status_code == 401

        # Unsupported algorithm rejected in all 4 functions
        bad_alg_cfg = SimpleNamespace(**{**settings.__dict__, "jwt_algorithm": "none"})
        monkeypatch.setattr("app.core.security.get_settings", lambda: bad_alg_cfg)
        for fn in (lambda: create_access_token("u1"), lambda: decode_access_token(tok1), lambda: create_refresh_token("u1"), lambda: decode_refresh_token(tok1)):
            with pytest.raises(APIError) as exc_a:
                fn()
            assert exc_a.value.status_code == 500
        monkeypatch.setattr("app.core.security.get_settings", get_settings)

        # decode_access_token: legacy 'type' claim fallback when 'token_type' absent (kills L113 or->and)
        now_ts = int(time.time())
        legacy_access = jwt.encode(
            {"sub": "u1", "jti": "j1", "iss": settings.jwt_issuer, "aud": settings.jwt_audience, "type": "access", "iat": now_ts - 10, "exp": now_ts + 300},
            secret,
            algorithm="HS256",
        )
        assert decode_access_token(legacy_access)["sub"] == "u1"

        # decode_access_token: bad jti (empty/whitespace/bool), bad exp/iat (bool, exp == iat, exp < iat, exp == iat + 1 valid) (kills L123, L129, L135)
        for bad_claims in (
            {"sub": "u1", "jti": "   ", "iss": settings.jwt_issuer, "aud": settings.jwt_audience, "token_type": "access", "iat": now_ts - 10, "exp": now_ts + 300},
            {"sub": "u1", "jti": True, "iss": settings.jwt_issuer, "aud": settings.jwt_audience, "token_type": "access", "iat": now_ts - 10, "exp": now_ts + 300},
            {"sub": "u1", "jti": "j1", "iss": settings.jwt_issuer, "aud": settings.jwt_audience, "token_type": "access", "iat": True, "exp": now_ts + 300},
            {"sub": "u1", "jti": "j1", "iss": settings.jwt_issuer, "aud": settings.jwt_audience, "token_type": "access", "iat": now_ts + 50, "exp": now_ts + 50},
        ):
            bad_jwt = jwt.encode(bad_claims, secret, algorithm="HS256")
            with pytest.raises(APIError) as exc:
                decode_access_token(bad_jwt)
            assert exc.value.status_code == 401

        # create_refresh_token: empty sub rejected, default role, expires in future (kills L151, L160, L169)
        with pytest.raises(APIError) as exc_sub:
            create_refresh_token("   ")
        assert exc_sub.value.status_code == 400

        rt, rt_ttl = create_refresh_token("u-ref", role="")
        assert rt_ttl > 0
        decoded_rt = decode_refresh_token(rt)
        assert decoded_rt["role"] == "developer"
        assert decoded_rt["exp"] > decoded_rt["iat"]

        # decode_refresh_token: legacy 'type' fallback, bool sub, empty sub, expired refresh
        legacy_rt = jwt.encode(
            {"sub": "u-ref", "jti": "jr1", "iss": settings.jwt_issuer, "aud": settings.jwt_audience, "type": "refresh", "iat": now_ts - 10, "exp": now_ts + 300},
            secret,
            algorithm="HS256",
        )
        assert decode_refresh_token(legacy_rt)["sub"] == "u-ref"

        for bad_rt_claims in (
            {"sub": True, "jti": "jr1", "iss": settings.jwt_issuer, "aud": settings.jwt_audience, "token_type": "refresh", "iat": now_ts - 10, "exp": now_ts + 300},
            {"sub": "   ", "jti": "jr1", "iss": settings.jwt_issuer, "aud": settings.jwt_audience, "token_type": "refresh", "iat": now_ts - 10, "exp": now_ts + 300},
            {"sub": "u-ref", "jti": "jr1", "iss": settings.jwt_issuer, "aud": settings.jwt_audience, "token_type": "refresh", "iat": now_ts - 200, "exp": now_ts - 100},
        ):
            bad_rt = jwt.encode(bad_rt_claims, secret, algorithm="HS256")
            with pytest.raises(APIError) as exc:
                decode_refresh_token(bad_rt)
            assert exc.value.status_code == 401
    finally:
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 5. app.core.auth (kills blocklist cache eviction, pub/sub, CSRF, middleware)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auth_blocklist_eviction_pubsub_csrf_and_middleware(monkeypatch):
    # Cache eviction at _MAX_BLOCKLIST_CACHE_ENTRIES (kills L35, L36, L39, L40, L47)
    core_auth.clear_blocklist_cache()
    monkeypatch.setattr(core_auth, "_MAX_BLOCKLIST_CACHE_ENTRIES", 4)
    now = [1000.0]
    monkeypatch.setattr("app.core.auth.time.monotonic", lambda: now[0])

    core_auth._cache_blocklist_entry("j0", False, 10.0)  # exp 1010
    core_auth._cache_blocklist_entry("j1", False, 100.0)
    core_auth._cache_blocklist_entry("j2", False, 100.0)
    core_auth._cache_blocklist_entry("j3", False, 100.0)
    assert len(core_auth._BLOCKLIST_CACHE) == 4

    # Exact expiry boundary now == 1010.0 prunes j0 before adding j4
    now[0] = 1010.0
    core_auth._cache_blocklist_entry("j4", False, 100.0)
    assert "j0" not in core_auth._BLOCKLIST_CACHE
    assert len(core_auth._BLOCKLIST_CACHE) == 4

    # All live -> evicts _MAX_BLOCKLIST_CACHE_ENTRIES // 4 = 1 oldest (j1)
    core_auth._cache_blocklist_entry("j5", False, 100.0)
    assert "j1" not in core_auth._BLOCKLIST_CACHE
    assert len(core_auth._BLOCKLIST_CACHE) == 4

    # revoke_token_in_cache stores is_revoked=True (kills L47 True->False)
    core_auth.revoke_token_in_cache("revoked-jti")
    assert core_auth._BLOCKLIST_CACHE["revoked-jti"][0] is True

    # publish_token_revocation: empty jti no-op; explicit client; fallback get_redis() (kills L52, L55, L56)
    published = []

    class FakePub:
        def publish(self, ch, val):
            published.append((ch, val))

    core_auth.publish_token_revocation("", redis_client=FakePub())
    assert published == []
    core_auth.publish_token_revocation("jti-pub-1", redis_client=FakePub())
    assert published == [("auth:revocations", "jti-pub-1")]
    monkeypatch.setattr(core_auth, "get_redis", lambda: FakePub())
    core_auth.publish_token_revocation("jti-pub-2")
    assert published[-1] == ("auth:revocations", "jti-pub-2")

    # revocation_subscriber_loop consumes bytes & str messages then exits on stop_event (kills L65, L72, L74, L77)
    core_auth.clear_blocklist_cache()
    stop_event = asyncio.Event()
    msgs = [
        {"type": "message", "data": b"jti-from-bytes"},
        {"type": "message", "data": "jti-from-str"},
        {"type": "subscribe", "data": 1},
    ]

    class FakePubSub:
        def __init__(self):
            self.closed = False
            self.unsubscribed = False

        async def subscribe(self, ch):
            pass

        async def get_message(self, **kwargs):
            if msgs:
                return msgs.pop(0)
            stop_event.set()
            return None

        async def unsubscribe(self, ch):
            self.unsubscribed = True

        async def close(self):
            self.closed = True

    ps = FakePubSub()

    class FakeAsyncRedisPS:
        def pubsub(self):
            return ps

    async def fake_get_async():
        return FakeAsyncRedisPS()

    monkeypatch.setattr(core_auth, "get_redis_async", fake_get_async)
    await core_auth.revocation_subscriber_loop(stop_event=stop_event)
    assert core_auth._BLOCKLIST_CACHE["jti-from-bytes"][0] is True
    assert core_auth._BLOCKLIST_CACHE["jti-from-str"][0] is True
    assert ps.unsubscribed is True and ps.closed is True

    # _claim_role edge cases (kills L316, L319)
    assert core_auth._claim_role({}) == "developer"
    assert core_auth._claim_role({"role": "   "}) == "developer"
    assert core_auth._claim_role({"role": "viewer"}) == "viewer"
    assert core_auth._claim_role({"role": "ADMIN"}) == "admin"
    assert core_auth._claim_role({"role": "hacker"}) == "viewer"

    # _get_token_and_source & _get_token (kills L356, L359, L366)
    req_bearer = _make_req(headers={"Authorization": "Bearer tok-b"})
    assert core_auth._get_token_and_source(req_bearer) == ("tok-b", "bearer")
    assert core_auth._get_token(req_bearer) == "tok-b"
    req_basic = _make_req(headers={"Authorization": "Basic abc"})
    assert core_auth._get_token_and_source(req_basic) == (None, "none")
    req_cookie = _make_req(cookies={get_settings().auth_cookie_name: "tok-c"})
    assert core_auth._get_token_and_source(req_cookie) == ("tok-c", "cookie")

    # csrf_origin_error & _is_trusted_origin in production vs non-production (kills L325-350)
    prod_settings = SimpleNamespace(
        is_production=True,
        cors_origins=["https://app.example.com"],
        cors_origin_regex=r"https://[a-z]+\.preview\.example\.com",
        effective_cors_origin_regex=r"https://[a-z]+\.preview\.example\.com",
    )
    monkeypatch.setattr(core_auth, "get_settings", lambda: prod_settings)
    assert core_auth._is_trusted_origin("https://app.example.com/") is True
    assert core_auth._is_trusted_origin("https://pr1.preview.example.com") is False  # digits not in [a-z]+
    assert core_auth._is_trusted_origin("https://pr.preview.example.com") is True
    assert core_auth._is_trusted_origin("https://app.example.com.evil.com") is False

    assert core_auth.csrf_origin_error(_make_req(headers={"Origin": "https://app.example.com"})) is None
    assert core_auth.csrf_origin_error(_make_req(headers={"Origin": "https://evil.com"})) == "Cross-origin request rejected."
    assert core_auth.csrf_origin_error(_make_req()) == "Origin header is required for cookie-authenticated requests."
    assert core_auth.csrf_origin_error(_make_req(headers={"Referer": "not-a-url"})) == "Cross-origin request rejected."
    assert core_auth.csrf_origin_error(_make_req(headers={"Referer": "https://app.example.com/page"})) is None
    assert core_auth.csrf_origin_error(_make_req(headers={"Referer": "https://evil.com/page"})) == "Cross-origin request rejected."


# ---------------------------------------------------------------------------
# 6. scanner.walker (kills classify_file, skip extensions, binary, gitignore, limits)
# ---------------------------------------------------------------------------


def test_walker_classify_file_and_all_filtering_paths(tmp_path: Path):
    # Extension split sets (kills L40, L41)
    assert ".png" in _SKIP_SINGLE_EXTENSIONS
    assert ".min.js" not in _SKIP_SINGLE_EXTENSIONS
    assert ".min.js" in _SKIP_MULTI_EXTENSIONS
    assert ".png" not in _SKIP_MULTI_EXTENSIONS

    # classify_file all categories & branches (kills L98-L112)
    assert classify_file("Dockerfile", "unknown") == CATEGORY_BUILD
    assert classify_file("Dockerfile.prod", "unknown") == CATEGORY_BUILD
    assert classify_file(".github/workflows/ci.yml", "unknown") == CATEGORY_BUILD
    assert classify_file("tests/helper.py", "python") == CATEGORY_TEST
    assert classify_file("src/test_auth.py", "python") == CATEGORY_TEST
    assert classify_file("src/auth_test.go", "go") == CATEGORY_TEST
    assert classify_file("src/App.spec.ts", "typescript") == CATEGORY_TEST
    assert classify_file("src/testimony.py", "python") == CATEGORY_SOURCE  # 'test' followed by lowercase 'i'
    assert classify_file("src/app.py", "python") == CATEGORY_SOURCE
    assert classify_file("docs/guide.md", "unknown") == CATEGORY_DOCS
    assert classify_file("README", "unknown") == CATEGORY_DOCS
    assert classify_file("config.yaml", "unknown") == CATEGORY_CONFIG
    assert classify_file(".editorconfig", "unknown") == CATEGORY_CONFIG
    assert classify_file("myrc", "unknown") == CATEGORY_CONFIG
    assert classify_file("random_blob", "unknown") == CATEGORY_OTHER

    # FileWalker: skip dirs, skip filenames, single & multi extensions, binary, empty file, nested .gitignore, symlinks
    (tmp_path / ".gitignore").write_text("ignored_root.py\nignored_dir/\n", encoding="utf-8")
    (tmp_path / "ignored_root.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "ignored_dir").mkdir()
    (tmp_path / "ignored_dir" / "inside.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "pkg.js").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "package-lock.json").write_text("{}", encoding="utf-8")
    (tmp_path / "logo.png").write_bytes(b"png")
    (tmp_path / "bundle.min.js").write_text("var a=1;", encoding="utf-8")
    (tmp_path / "binary.py").write_bytes(b"abc\x00def")
    (tmp_path / "empty.py").write_text("", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / ".gitignore").write_text("local_skip.py\n", encoding="utf-8")
    (tmp_path / "src" / "local_skip.py").write_text("skip", encoding="utf-8")
    (tmp_path / "src" / "keep.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "local_skip.py").write_text("def kept_in_other():\n    return 2\n", encoding="utf-8")

    # Symlink skipped safely
    try:
        (tmp_path / "link.py").symlink_to(tmp_path / "src" / "keep.py")
    except OSError:
        pass

    walker = FileWalker(max_file_size_bytes=1024, max_files=100)
    results = walker.walk(str(tmp_path))
    paths = [r.path for r in results]
    assert "src/keep.py" in paths
    assert "other/local_skip.py" in paths
    assert "empty.py" in paths
    assert "ignored_root.py" not in paths
    assert "ignored_dir/inside.py" not in paths
    assert "node_modules/pkg.js" not in paths
    assert "package-lock.json" not in paths
    assert "logo.png" not in paths
    assert "bundle.min.js" not in paths
    assert "binary.py" not in paths
    assert "src/local_skip.py" not in paths
    assert "link.py" not in paths
    assert paths == sorted(paths)

    # _is_binary returns True for nonexistent file (OSError branch)
    assert walker._is_binary(str(tmp_path / "does_not_exist.bin")) is True
    # _load_gitignore returns None for missing dir
    assert FileWalker._load_gitignore(str(tmp_path / "other")) is None
