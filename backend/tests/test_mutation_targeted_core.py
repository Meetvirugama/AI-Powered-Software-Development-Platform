"""Targeted tests closing mutation-testing gaps across core security, RAG, scanning, and agent services."""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from ai.retrieval.base import CodeChunk
from ai.retrieval.fusion import RRFFusion
from app.core import auth as core_auth
from app.core.config import get_settings
from app.core.errors import APIError
from app.core.rate_limit import (
    BoundedInMemoryRateLimitStore,
    InMemoryRateLimitStore,
    RateLimitMiddleware,
    _fallback_ai_store,
    client_ip,
)
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_access_token,
    decode_refresh_token,
)
from app.services.bug_validation_service import BugValidationService
from app.services.test_mutation_service import CodeMutant, MutationTestingService
from scanner.walker import FileWalker, is_secret_file
from scripts.seed_database import seed as seed_database_fn


def _make_request(path: str = "/api/v1/tasks", headers: dict[str, str] | None = None, client_host: str = "10.0.0.5") -> Request:
    raw = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    return Request({"type": "http", "method": "POST", "path": path, "headers": raw, "client": (client_host, 12345)})


# ---------------------------------------------------------------------------
# 1. app.core.rate_limit
# ---------------------------------------------------------------------------


def test_rate_limit_in_memory_and_bounded_stores_pruning_and_expiry(monkeypatch):
    mem = InMemoryRateLimitStore()
    assert mem.hit("k1", 60) == 1
    assert mem.hit("k1", 60) == 2

    now = [1000.0]
    monkeypatch.setattr("app.core.rate_limit.time.time", lambda: now[0])

    store = BoundedInMemoryRateLimitStore(max_keys=4)
    assert store.hit("a", 10) == 1
    assert store.hit("a", 10) == 2
    # Expires at 1000 + 10 + 5 = 1015
    now[0] = 1014.9
    assert store.hit("a", 10) == 3
    now[0] = 1015.0  # boundary >= expires_at resets counter
    assert store.hit("a", 10) == 1

    # Fill to max_keys and ensure oldest quarter eviction works when none expired
    store.reset()
    now[0] = 2000.0
    for idx in range(4):
        store.hit(f"key_{idx}", 60)
    assert len(store._counts) == 4
    store.hit("key_4", 60)
    # 1 oldest evicted (4 // 4 = 1), then key_4 added -> 4 entries
    assert "key_0" not in store._counts
    assert len(store._counts) == 4


def test_rate_limit_client_ip_and_middleware_429_and_ai_fallback(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "false")
    get_settings.cache_clear()
    try:
        req = _make_request(headers={"X-Forwarded-For": "203.0.113.9, 10.0.0.1"}, client_host="192.168.1.10")
        assert client_ip(req) == "192.168.1.10"

        monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
        get_settings.cache_clear()
        assert client_ip(req) == "203.0.113.9"

        # Middleware enforces count > limit -> 429 + Retry-After + X-RateLimit headers
        mini_app = FastAPI()

        @mini_app.post("/api/v1/repositories/{repo_id}/chat/stream")
        async def chat_stream(repo_id: str):
            return {"ok": True}

        # Add RateLimitMiddleware first, then outer middleware that sets state.user_id before RateLimitMiddleware runs
        mini_app.add_middleware(RateLimitMiddleware, api_prefix="/api/v1")

        @mini_app.middleware("http")
        async def attach_user(request: Request, call_next):
            request.state.user_id = "user-123"
            return await call_next(request)

        # Simulate Redis outage on AI endpoint so BoundedInMemoryRateLimitStore fallback runs
        _fallback_ai_store.reset()

        class FailingStore:
            def hit(self, key: str, window_seconds: int) -> int:
                raise ConnectionError("redis down")

        monkeypatch.setattr("app.core.rate_limit.get_rate_limit_store", lambda: FailingStore())
        client = TestClient(mini_app)

        # Chat limit is 30 -> 30 succeed, 31st triggers 429 RATE_LIMITED
        last_ok = None
        for _ in range(30):
            last_ok = client.post("/api/v1/repositories/r1/chat/stream")
            assert last_ok.status_code == 200
        assert last_ok is not None
        assert last_ok.headers["X-RateLimit-Limit"] == "30"
        assert last_ok.headers["X-RateLimit-Remaining"] == "0"

        blocked = client.post("/api/v1/repositories/r1/chat/stream")
        assert blocked.status_code == 429
        assert int(blocked.headers["Retry-After"]) >= 1
        assert blocked.json()["error"]["code"] == "RATE_LIMITED"
    finally:
        _fallback_ai_store.reset()
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 2. app.core.security & app.core.auth
# ---------------------------------------------------------------------------


def test_security_token_validation_edge_cases(monkeypatch):
    monkeypatch.setenv("JWT_SECRET", "a-very-strong-unit-test-secret-32chars!")
    get_settings.cache_clear()
    try:
        with pytest.raises(APIError):
            create_access_token("   ")
        with pytest.raises(APIError):
            decode_access_token("   ")
        with pytest.raises(APIError):
            decode_refresh_token("   ")

        settings = get_settings()
        # Craft refresh token -> must fail decode_access_token
        refresh_tok, refresh_ttl = create_refresh_token("user-1", role="ADMIN")
        assert refresh_ttl == settings.jwt_refresh_expire_days * 86400
        with pytest.raises(APIError):
            decode_access_token(refresh_tok)

        # Craft access token -> must fail decode_refresh_token
        access_tok, access_ttl = create_access_token("user-2", role="VIEWER", permissions=["read"])
        assert access_ttl == settings.jwt_expire_minutes * 60
        decoded = decode_access_token(access_tok)
        assert decoded["role"] == "viewer"
        assert decoded["permissions"] == ["read"]
        with pytest.raises(APIError):
            decode_refresh_token(access_tok)

        # exp <= iat rejected
        bad_time_tok = jwt.encode(
            {
                "sub": "u1", "jti": "j1", "iss": settings.jwt_issuer, "aud": settings.jwt_audience,
                "token_type": "access", "iat": 9999999999, "exp": 9999999999,
            },
            settings.jwt_secret,
            algorithm=settings.jwt_algorithm,
        )
        with pytest.raises(APIError):
            decode_access_token(bad_time_tok)

        # boolean sub rejected
        bool_sub_tok = jwt.encode(
            {
                "sub": True, "jti": "j1", "iss": settings.jwt_issuer, "aud": settings.jwt_audience,
                "token_type": "access", "iat": 1000000, "exp": 9999999999,
            },
            settings.jwt_secret,
            algorithm=settings.jwt_algorithm,
        )
        with pytest.raises(APIError):
            decode_access_token(bool_sub_tok)
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_auth_live_blocklist_cache_and_role_degradation(monkeypatch):
    from app.core.redis import get_redis as default_get_redis

    core_auth.clear_blocklist_cache()
    calls = {"exists": 0}

    class AsyncRedisStub:
        async def exists(self, key: str) -> int:
            calls["exists"] += 1
            return 0

    async def fake_async_redis():
        return AsyncRedisStub()

    # Ensure get_redis matches default_get_redis so is_live_environment=True and _BLOCKLIST_CACHE runs
    monkeypatch.setattr(core_auth, "get_redis", default_get_redis)
    monkeypatch.setattr(core_auth, "get_redis_async", fake_async_redis)
    assert await core_auth._is_token_blocklisted_async("live-jti-1") is False
    # Second check hits bounded in-process cache without calling Redis again
    assert await core_auth._is_token_blocklisted_async("live-jti-1") is False
    assert calls["exists"] == 1

    # Unknown role safely degrades to viewer
    assert core_auth._claim_role({"role": "super_root_unknown"}) == "viewer"
    assert core_auth._claim_role({"role": "ADMIN"}) == "admin"


# ---------------------------------------------------------------------------
# 3. scripts.seed_database safety guard
# ---------------------------------------------------------------------------


def test_seed_database_guard_rejects_partial_flags_strictly(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@prod-db.example.com:5432/app")
    get_settings.cache_clear()
    try:
        for force, understand in ((False, False), (True, False), (False, True)):
            with pytest.raises(SystemExit) as exc_info:
                seed_database_fn(force=force, i_understand=understand)
            assert exc_info.value.code == 1
    finally:
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 4. scanner.walker boundaries & allowlist
# ---------------------------------------------------------------------------


def test_walker_secret_allowlist_and_size_and_file_limits(tmp_path: Path):
    assert is_secret_file(".env.example") is False
    assert is_secret_file(".env.sample") is False
    assert is_secret_file(".env.template") is False
    assert is_secret_file("dev.env.example") is False
    assert is_secret_file(".env") is True
    assert is_secret_file(".env.local") is True
    assert is_secret_file("id_rsa") is True
    assert is_secret_file("cert.pem") is True

    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    (tmp_path / ".env.example").write_text("SECRET=", encoding="utf-8")
    (tmp_path / "exact.py").write_text("a" * 20, encoding="utf-8")
    (tmp_path / "toolarge.py").write_text("a" * 21, encoding="utf-8")
    (tmp_path / "extra.py").write_text("x = 1", encoding="utf-8")

    walker = FileWalker(max_file_size_bytes=20, max_files=2)
    files = walker.walk(str(tmp_path))
    paths = [f.path for f in files]
    assert ".env" not in paths
    assert "toolarge.py" not in paths
    assert len(paths) == 2
    assert ".env.example" in paths
    assert "exact.py" in paths


# ---------------------------------------------------------------------------
# 5. ai.retrieval.fusion boundaries
# ---------------------------------------------------------------------------


def _chunk(cid: uuid.UUID, score: float = 0.5) -> CodeChunk:
    return CodeChunk(
        id=cid, repository_id=uuid.uuid4(), file_id=uuid.uuid4(), symbol_id=None,
        content="def f(): pass", token_count=5, start_line=1, end_line=2,
        content_hash="h", score=score, file_path="a.py",
    )


def test_fusion_exact_identifier_boundaries_and_edge_inputs():
    # Exact <= 4 words with identifier symbol cues -> exact_symbol; 5 words -> conceptual
    assert RRFFusion.detect_query_intent("auth.verify_token") == "exact_symbol"
    assert RRFFusion.detect_query_intent("a b c foo_bar") == "exact_symbol"
    assert RRFFusion.detect_query_intent("plain English sentence without symbols") == "conceptual"
    assert RRFFusion.detect_query_intent("how does foo bar baz qux work") == "conceptual"

    fusion = RRFFusion()
    c1, c2 = _chunk(uuid.uuid4()), _chunk(uuid.uuid4())
    assert fusion.fuse([], top_n=5) == []
    assert fusion.fuse([[c1]], top_n=0) == []
    assert fusion.fuse([[c1]], top_n=-1) == []

    fused = fusion.fuse([c1, c2], [c2], top_n=2)
    assert [c.id for c in fused] == [c2.id, c1.id]


# ---------------------------------------------------------------------------
# 6. app.services.bug_validation_service
# ---------------------------------------------------------------------------


def test_bug_validation_service_counterevidence_and_evidence_levels():
    svc = BugValidationService()

    # Refuted by sanitizer on SQL/XSS finding -> REFUTED
    refuted_sql = svc.validate_candidate(
        title="SQL injection in search",
        category="security",
        evidence="cursor.execute(sql, params)",
        source_type="AI",
        sanitizers=["parameterized prepared statement via sqlalchemy text()"],
    )
    assert refuted_sql.is_refuted is True
    assert refuted_sql.to_dict()["is_refuted"] is True
    assert refuted_sql.evidence_level == "REFUTED"

    # Reproducing execution -> PROVEN
    reproduced = svc.validate_candidate(
        title="Division by zero",
        category="arithmetic",
        evidence="x / y",
        source_type="STATIC",
        reproduction_status="REPRODUCED",
    )
    assert reproduced.evidence_level == "PROVEN"
    assert reproduced.confidence == "high"
    assert reproduced.reproduction_status == "REPRODUCED"

    # Unindexed + AI -> NEEDS_CONTEXT with low confidence
    needs_ctx = svc.validate_candidate(
        title="Race condition",
        category="concurrency",
        evidence="shared dict access",
        source_type="AI",
        missing_context=["external queue consumer unindexed"],
    )
    assert needs_ctx.evidence_level == "NEEDS_CONTEXT"
    assert needs_ctx.confidence == "low"

    # STATIC without reproduction or trace -> SUSPECTED; associated_tests only adds note (never counterevidence)
    static_unverified = svc.validate_candidate(
        title="Unchecked null deref",
        category="null_pointer",
        evidence="user.profile.email",
        source_type="STATIC",
        associated_tests=[SimpleNamespace(test_symbol_name="test_mul")],
    )
    assert static_unverified.evidence_level == "SUSPECTED"
    assert static_unverified.is_refuted is False
    assert static_unverified.counterevidence == []
    assert "not treated as mitigation" in static_unverified.validation_notes

    # STATIC with dependency trace -> STRONG + high confidence
    static_traced = svc.validate_candidate(
        title="Integer overflow",
        category="arithmetic",
        evidence="a * b",
        source_type="STATIC",
        has_dependency_trace=True,
    )
    assert static_traced.evidence_level == "STRONG"
    assert static_traced.confidence == "high"

    # Mitigating null guard refutes null candidate -> REFUTED with is_refuted=True
    guarded_null = svc.validate_candidate(
        title="None deref",
        category="null",
        evidence="u.name",
        source_type="STATIC",
        guards=["if u is None: return"],
    )
    assert guarded_null.is_refuted is True
    assert guarded_null.evidence_level == "REFUTED"
    assert len(guarded_null.counterevidence) == 1

    # AI with dependency trace and no counterevidence -> STRONG + medium confidence
    ai_traced = svc.validate_candidate(
        title="Cross-module bug",
        category="logic",
        evidence="bad flow",
        source_type="AI",
        has_dependency_trace=True,
    )
    assert ai_traced.evidence_level == "STRONG"
    assert ai_traced.confidence == "medium"


# ---------------------------------------------------------------------------
# 7. app.services.test_mutation_service
# ---------------------------------------------------------------------------


def test_mutation_service_syntax_error_logical_mutator_and_scoring():
    svc = MutationTestingService()
    assert svc.generate_mutants("def broken(:", max_mutants=5) == []

    src = "def check(a, b):\n    return a > 0 and b > 0\n"
    mutants = svc.generate_mutants(src, max_mutants=10)
    op_types = {m.operator_type for m in mutants}
    assert any(op.startswith("BoolOp:") for op in op_types)
    assert any(op.startswith("Compare:") for op in op_types)

    # Empty mutants -> 0.0 score
    empty_report = svc.evaluate_mutants([], lambda _: (True, None))
    assert empty_report.mutation_score == 0.0
    assert empty_report.total_mutants == 0

    m1 = CodeMutant("MUT-1", "RELATIONAL", 2, "a > 0", "a < 0", src)
    m2 = CodeMutant("MUT-2", "LOGICAL", 2, "and", "or", src)
    m3 = CodeMutant("MUT-3", "CONSTANT", 2, "0", "1", src)

    calls = {"n": 0}

    def executor(_code: str) -> tuple[bool, str | None]:
        calls["n"] += 1
        if calls["n"] == 1:
            return False, "AssertionError"
        if calls["n"] == 2:
            raise TimeoutError("timed out")
        return True, None

    report = svc.evaluate_mutants([m1, m2, m3], executor)
    assert report.total_mutants == 3
    assert report.killed_mutants == 1
    assert report.timeout_mutants == 1
    assert report.survived_mutants == 1
    assert report.mutation_score == 33.33


# ---------------------------------------------------------------------------
# 8. sandbox.command_runner stream drain & command policy without Docker
# ---------------------------------------------------------------------------


def test_command_runner_stream_drain_limits_and_policy_validation():
    import io
    from sandbox.command_runner import WorkspaceCommandRunner, _drain_and_capture_stream
    from sandbox.exceptions import WorkspacePolicyViolationError

    exact_holder: dict[str, object] = {}
    _drain_and_capture_stream(io.BytesIO(b"A" * 10), 10, exact_holder)
    assert exact_holder["data"] == b"A" * 10
    assert exact_holder["truncated"] is False

    over_holder: dict[str, object] = {}
    _drain_and_capture_stream(io.BytesIO(b"B" * 15), 10, over_holder)
    assert over_holder["data"] == b"B" * 10
    assert over_holder["truncated"] is True

    runner = WorkspaceCommandRunner()
    runner.validate_command("pytest", ["-q", "tests/"])
    runner.validate_command("git", ["status"])

    for bad_cmd, bad_args in (
        ("", []),
        ("python\x00", []),
        ("/usr/bin/python", []),
        ("rm", ["-rf", "/"]),
        ("python", ["a.py; echo hi"]),
        ("git", ["push"]),
        ("git", ["pull"]),
    ):
        with pytest.raises(WorkspacePolicyViolationError):
            runner.validate_command(bad_cmd, bad_args)
