"""Stage-level latency and token usage telemetry (Week 2 Section 12 Item 14, B-14).

Tracks:
1. Stage-level latencies:
   - target_resolution_ms
   - context_assembly_ms
   - static_analysis_ms
   - llm_inference_ms
   - post_processing_ms
   - total_latency_ms
2. Token consumption:
   - prompt_tokens
   - completion_tokens
   - total_tokens
   - context_budget_tokens
   - context_utilized_tokens
3. Cost estimation (USD) based on standard provider pricing:
   - Gemini Flash: ~$0.075 / 1M input, ~$0.30 / 1M output
4. Structured logging and persistence into AnalysisRun.result_payload["stage_metrics"].
"""

from __future__ import annotations

import contextlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Generator

from app.core.logging import request_id_context

logger = logging.getLogger(__name__)

# Model-aware pricing estimates (USD per 1M tokens: input_price, output_price)
MODEL_TOKEN_PRICING: dict[str, tuple[float, float]] = {
    # Gemini models
    "gemini-3.8-flash": (0.075, 0.30),
    "gemini-3.8-flash-lite": (0.075, 0.30),
    "gemini-2.5-flash": (0.075, 0.30),
    "gemini-2.5-flash-lite": (0.075, 0.30),
    "gemini-3.5-flash-lite": (0.075, 0.30),
    "gemini-3.5-flash": (0.075, 0.30),
    "gemini-flash-lite-latest": (0.075, 0.30),
    "gemini-flash-lite": (0.075, 0.30),
    "gemini-2.0-flash-lite": (0.075, 0.30),
    "gemini-flash-latest": (0.075, 0.30),
    "gemini-1.5-flash": (0.075, 0.30),
    "gemini-2.0-flash": (0.075, 0.30),
    "gemini-1.5-pro": (1.25, 5.00),
    "gemini-pro": (1.25, 5.00),
    # Groq / OSS models
    "openai/gpt-oss-120b": (0.15, 0.60),
    "openai/gpt-oss-20b": (0.05, 0.20),
    "llama-3.3-70b-versatile": (0.59, 0.79),
    "llama-3.1-8b-instant": (0.05, 0.08),
    "qwen/qwen3.8-27b": (0.05, 0.20),
    "allam-2-7b": (0.05, 0.15),
}

PROVIDER_DEFAULT_PRICING: dict[str, tuple[float, float]] = {
    "gemini": (0.075, 0.30),
    "groq": (0.15, 0.60),
    "default": (0.075, 0.30),
}


def get_token_pricing(
    provider: str | None = None, model: str | None = None
) -> tuple[float, float]:
    """
    Resolve (input_price_per_1m, output_price_per_1m) for a given provider and model.
    Resolves model-specific rates first, falling back to provider defaults.
    """
    if model:
        norm_model = model.strip().lower().removeprefix("models/")
        if norm_model in MODEL_TOKEN_PRICING:
            return MODEL_TOKEN_PRICING[norm_model]
        for k, pricing in MODEL_TOKEN_PRICING.items():
            if norm_model.startswith(k) or k.startswith(norm_model):
                return pricing

    prov_key = (provider or "default").strip().lower()
    return PROVIDER_DEFAULT_PRICING.get(prov_key, PROVIDER_DEFAULT_PRICING["default"])


@dataclass
class StageMetrics:
    """Encapsulates execution latency and token metrics across analysis pipeline stages."""

    stages_ms: dict[str, float] = field(default_factory=dict)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    context_budget_tokens: int = 0
    context_utilized_tokens: int = 0
    provider: str | None = None
    model: str | None = None
    estimated_cost_usd: float = 0.0
    total_latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Convert metrics to a JSON-serializable dictionary."""
        return {
            "stages_ms": {k: round(v, 2) for k, v in self.stages_ms.items()},
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "context_budget_tokens": self.context_budget_tokens,
            "context_utilized_tokens": self.context_utilized_tokens,
            "provider": self.provider,
            "model": self.model,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
            "total_latency_ms": round(self.total_latency_ms, 2),
        }


class StageExecutionTimer:
    """Measures latency across pipeline stages and tracks token usage."""

    def __init__(self, feature_name: str, *, context_budget: int = 10_000) -> None:
        self.feature_name = feature_name
        self.start_time = time.perf_counter()
        self.stages_ms: dict[str, float] = {}
        self.prompt_tokens: int = 0
        self.completion_tokens: int = 0
        self.total_tokens: int = 0
        self.context_budget_tokens: int = context_budget
        self.context_utilized_tokens: int = 0
        self.provider: str | None = None
        self.model: str | None = None

    @contextlib.contextmanager
    def measure(self, stage_name: str) -> Generator[None, None, None]:
        """Context manager to measure the execution time of a specific pipeline stage."""
        t0 = time.perf_counter()
        try:
            yield
        finally:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.stages_ms[stage_name] = self.stages_ms.get(stage_name, 0.0) + elapsed_ms

    def record_tokens(
        self,
        *,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int | None = None,
        context_utilized: int | None = None,
    ) -> None:
        """Record token usage metrics."""
        self.prompt_tokens += prompt_tokens
        self.completion_tokens += completion_tokens
        if total_tokens is not None:
            self.total_tokens = total_tokens
        else:
            self.total_tokens = self.prompt_tokens + self.completion_tokens
        if context_utilized is not None:
            self.context_utilized_tokens = context_utilized

    def add_tokens(
        self,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        *,
        provider: str | None = None,
        model: str | None = None,
    ) -> None:
        """Convenience method to record tokens and optional provider/model in one call."""
        self.record_tokens(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
        if provider is not None or model is not None:
            self.set_model_info(provider=provider, model=model)

    def set_model_info(self, *, provider: str | None, model: str | None) -> None:
        """Record provider and model metadata."""
        self.provider = provider
        self.model = model

    def finish(self) -> StageMetrics:
        """Calculate total execution time and estimated cost, log structured metrics, and return StageMetrics."""
        total_latency_ms = (time.perf_counter() - self.start_time) * 1000.0
        self.stages_ms["total_latency"] = total_latency_ms

        price_in, price_out = get_token_pricing(self.provider, self.model)
        cost_in = (self.prompt_tokens / 1_000_000.0) * price_in
        cost_out = (self.completion_tokens / 1_000_000.0) * price_out
        est_cost = cost_in + cost_out

        metrics = StageMetrics(
            stages_ms=self.stages_ms,
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
            total_tokens=self.total_tokens,
            context_budget_tokens=self.context_budget_tokens,
            context_utilized_tokens=self.context_utilized_tokens,
            provider=self.provider,
            model=self.model,
            estimated_cost_usd=est_cost,
            total_latency_ms=total_latency_ms,
        )

        logger.info(
            "stage_execution_metrics",
            extra={
                "request_id": request_id_context.get(),
                "feature": self.feature_name,
                "stages_ms": metrics.stages_ms,
                "tokens": {
                    "prompt": metrics.prompt_tokens,
                    "completion": metrics.completion_tokens,
                    "total": metrics.total_tokens,
                    "context_budget": metrics.context_budget_tokens,
                    "context_utilized": metrics.context_utilized_tokens,
                },
                "provider": metrics.provider,
                "model": metrics.model,
                "estimated_cost_usd": round(est_cost, 6),
                "total_latency_ms": round(total_latency_ms, 2),
            },
        )

        return metrics


class PipelinePerformanceTracker:
    """Lightweight stage timer and counter tracker for indexing, retrieval, and chat prep."""

    def __init__(self, operation_name: str, *, slow_thresholds_ms: dict[str, float] | None = None) -> None:
        self.operation_name = operation_name
        self._start = time.perf_counter()
        self.stages_ms: dict[str, float] = {}
        self.counters: dict[str, int] = {}
        self.metadata: dict[str, Any] = {}
        self._thresholds = dict(slow_thresholds_ms or {})

    @contextlib.contextmanager
    def measure(self, stage_name: str) -> Generator[None, None, None]:
        """Accumulate elapsed milliseconds for ``stage_name``."""
        t0 = time.perf_counter()
        try:
            yield
        finally:
            self.record_stage(stage_name, (time.perf_counter() - t0) * 1000.0)

    def record_stage(self, stage_name: str, elapsed_ms: float) -> None:
        """Add ``elapsed_ms`` to ``stage_name``."""
        self.stages_ms[stage_name] = self.stages_ms.get(stage_name, 0.0) + max(0.0, float(elapsed_ms))

    def increment(self, counter_name: str, delta: int = 1) -> None:
        """Increment an integer counter."""
        self.counters[counter_name] = self.counters.get(counter_name, 0) + int(delta)

    def set_meta(self, key: str, value: Any) -> None:
        """Attach scalar/dict observability metadata (never raw secrets or source snippets)."""
        self.metadata[key] = value

    def total_ms(self) -> float:
        """Total elapsed wall time in milliseconds since tracker creation."""
        return (time.perf_counter() - self._start) * 1000.0

    def slow_stages(self) -> dict[str, float]:
        """Return stages whose accumulated duration meets or exceeds configured thresholds."""
        slow: dict[str, float] = {}
        for stage, threshold in self._thresholds.items():
            val = self.total_ms() if stage == "total_ms" else self.stages_ms.get(stage, 0.0)
            if val >= threshold:
                slow[stage] = round(val, 2)
        return slow

    @staticmethod
    def compute_token_utilization(tokens_used: int, token_budget: int) -> float:
        """Return bounded token-budget utilization ratio [0.0, ...]."""
        if token_budget <= 0:
            return 0.0
        return round(max(0, tokens_used) / float(token_budget), 4)

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable timing and counter snapshot."""
        timings = {k: round(v, 3) for k, v in self.stages_ms.items()}
        timings["total_ms"] = round(self.total_ms(), 3)
        return {
            "operation": self.operation_name,
            "timings_ms": timings,
            "counters": dict(self.counters),
            "metadata": dict(self.metadata),
        }

    def log_summary(self, *, event_name: str | None = None, debug_only: bool = False) -> dict[str, Any]:
        """Emit structured metrics at WARNING when slow, else DEBUG/INFO (zero secrets/code)."""
        snap = self.snapshot()
        slow = self.slow_stages()
        extra = {
            "request_id": request_id_context.get(),
            "operation": self.operation_name,
            "timings_ms": snap["timings_ms"],
            "counters": snap["counters"],
            "metadata": snap["metadata"],
        }
        if slow:
            extra["slow_stages_ms"] = slow
            logger.warning(event_name or f"{self.operation_name}_slow", extra=extra)
        elif debug_only:
            logger.debug(event_name or f"{self.operation_name}_metrics", extra=extra)
        else:
            logger.info(event_name or f"{self.operation_name}_metrics", extra=extra)
        return snap

