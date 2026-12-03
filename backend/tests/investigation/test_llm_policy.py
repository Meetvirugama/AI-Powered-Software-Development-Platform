"""Phase 4 tests: LLMBudgetGuard (T24, T25, T26), ProviderCircuitBreaker, and result caching."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from ai.llm.schemas import LLMRateLimitError, LLMRequest, LLMResponse, LLMUnavailableError, Message
from app.services.investigation.llm_policy import LLMBudgetGuard, ProviderCircuitBreaker


@dataclass
class _FakeCtx:
    policy: AnyPolicy = None
    checkpoint: AnyCkpt = None
    llm_call_records: list = field(default_factory=list)


def _ctx(*, llm_enabled: bool = True, token_budget: int = 5000, tokens_used: int = 0):
    return SimpleNamespace(
        policy=SimpleNamespace(llm_enabled=llm_enabled, token_budget=token_budget),
        checkpoint=SimpleNamespace(tokens_used=tokens_used, llm_calls=0),
        llm_call_records=[],
    )


def _req(prompt: str = "check line 10") -> LLMRequest:
    return LLMRequest(
        model="openai/gpt-oss-120b",
        messages=[Message(role="user", content=prompt)],
        temperature=0.0,
        max_tokens=200,
    )


def _resp(content: str = '{"hypotheses": []}', tin: int = 40, tout: int = 20) -> LLMResponse:
    return LLMResponse(
        content=content,
        model="openai/gpt-oss-120b",
        provider="groq",
        finish_reason="stop",
        input_tokens=tin,
        output_tokens=tout,
    )


@pytest.mark.asyncio
async def test_t24_rate_limit_429_waits_retry_after_and_counts_once():
    """T24: 429 with retry_after waits once, retries cleanly, and counts tokens once."""
    sleeps: list[float] = []
    calls = 0

    class _GW:
        provider = SimpleNamespace(provider_name="groq")

        async def generate(self, req):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise LLMRateLimitError("Rate limited", retry_after=2.0, provider="groq")
            return _resp()

    async def _fake_sleep(sec: float):
        sleeps.append(sec)

    guard = LLMBudgetGuard(_GW(), sleep_fn=_fake_sleep)
    ctx = _ctx()
    res = await guard.call(stage="hypotheses", request=_req(), est_tokens=100, ctx=ctx)

    assert res.status == "OK"
    assert calls == 2
    assert sleeps == [2.0]
    assert ctx.checkpoint.tokens_used == 60
    assert ctx.checkpoint.llm_calls == 1


@pytest.mark.asyncio
async def test_t25_circuit_breaker_opens_after_threshold_and_short_circuits():
    """T25: 5 consecutive failures open ProviderCircuitBreaker; 6th call returns CIRCUIT_OPEN."""
    calls = 0

    class _FailGW:
        provider = SimpleNamespace(provider_name="groq")

        async def generate(self, req):
            nonlocal calls
            calls += 1
            raise LLMUnavailableError("503 down", provider="groq")

    breaker = ProviderCircuitBreaker("groq", failure_threshold=5, cooldown_seconds=120.0)
    guard = LLMBudgetGuard(_FailGW(), breakers={"groq": breaker})
    ctx = _ctx()

    for i in range(4):
        r = await guard.call(stage="hypotheses", request=_req(f"p{i}"), est_tokens=10, ctx=ctx)
        assert r.status == "FAILED"

    r5 = await guard.call(stage="hypotheses", request=_req("p4"), est_tokens=10, ctx=ctx)
    assert r5.status == "CIRCUIT_OPEN"
    assert breaker.state == "OPEN"

    calls_before = calls
    r6 = await guard.call(stage="hypotheses", request=_req("p5"), est_tokens=10, ctx=ctx)
    assert r6.status == "CIRCUIT_OPEN"
    assert calls == calls_before  # gateway not touched while circuit OPEN


@pytest.mark.asyncio
async def test_t26_token_budget_and_policy_and_result_cache():
    """T26: Token budget exhaustion returns DENIED_BUDGET; identical prompts hit cache."""
    calls = 0

    class _GW:
        provider = SimpleNamespace(provider_name="groq")

        async def generate(self, req):
            nonlocal calls
            calls += 1
            return _resp()

    guard = LLMBudgetGuard(_GW())

    # Offline policy -> DENIED_POLICY
    r_pol = await guard.call(stage="hypotheses", request=_req("a"), est_tokens=10, ctx=_ctx(llm_enabled=False))
    assert r_pol.status == "DENIED_POLICY"

    # Budget exceeded -> DENIED_BUDGET
    r_bud = await guard.call(stage="hypotheses", request=_req("b"), est_tokens=200, ctx=_ctx(token_budget=100))
    assert r_bud.status == "DENIED_BUDGET"
    assert calls == 0

    # Cache hit skips gateway
    ctx = _ctx(token_budget=500)
    r1 = await guard.call(stage="hypotheses", request=_req("same"), est_tokens=100, ctx=ctx)
    r2 = await guard.call(stage="hypotheses", request=_req("same"), est_tokens=100, ctx=ctx)
    assert r1.status == "OK" and not r1.cache_hit
    assert r2.status == "OK" and r2.cache_hit
    assert calls == 1
