"""Investigation mode policies and stage ordering (§10, §19)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.core.config import get_settings

ALL_STAGE_ORDER: tuple[str, ...] = (
    "recon",
    "static",
    "paths",
    "hypotheses",
    "evidence",
    "verify_static",
    "reproduction",
    "verify_dynamic",
    "fix",
    "differential",
    "report",
)

DEEP_LOOP_STAGES: frozenset[str] = frozenset({"paths", "hypotheses", "evidence", "verify_static", "reproduction", "verify_dynamic"})

STAGE_TIMEOUTS: dict[str, float] = {
    "recon": 120.0,
    "static": 300.0,
    "paths": 120.0,
    "hypotheses": 180.0,
    "evidence": 180.0,
    "verify_static": 60.0,
    "reproduction": 600.0,
    "verify_dynamic": 60.0,
    "fix": 180.0,
    "differential": 600.0,
    "report": 60.0,
}


@dataclass
class InvestigationPolicy:
    """Resolved execution policy persisted onto `BugInvestigation.policy`."""

    mode: str
    llm_enabled: bool
    reproduction_enabled: bool
    propose_fixes: bool
    max_hypotheses: int
    max_depth: int
    max_iterations: int
    token_budget: int
    wall_clock_budget_s: int
    stages: list[str] = field(default_factory=lambda: list(ALL_STAGE_ORDER))
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "llm_enabled": self.llm_enabled,
            "reproduction_enabled": self.reproduction_enabled,
            "propose_fixes": self.propose_fixes,
            "max_hypotheses": self.max_hypotheses,
            "max_depth": self.max_depth,
            "max_iterations": self.max_iterations,
            "token_budget": self.token_budget,
            "wall_clock_budget_s": self.wall_clock_budget_s,
            "stages": self.stages,
            "notes": self.notes,
        }


def resolve_effective_policy(
    *,
    mode: str,
    options: dict[str, Any] | None = None,
    runner_available: bool | None = None,
) -> InvestigationPolicy:
    """Resolve effective mode policy, honoring runner availability and configured token budgets."""
    settings = get_settings()
    opts = dict(options or {})
    notes: list[str] = []

    clean_mode = (mode or "offline").strip().lower()
    if clean_mode not in ("offline", "hybrid", "deep"):
        clean_mode = "offline"

    llm_enabled = clean_mode in ("hybrid", "deep")
    if clean_mode == "offline":
        token_budget = 0
        max_depth = 2
        max_iterations = 1
        wall_clock = 900
    elif clean_mode == "hybrid":
        cap = int(getattr(settings, "investigation_token_budget_hybrid", 40_000))
        req_tokens = int(opts.get("token_budget", cap) or cap)
        token_budget = min(max(0, req_tokens), cap)
        max_depth = 3
        max_iterations = 1
        wall_clock = 1200
    else:
        cap = int(getattr(settings, "investigation_token_budget_deep", 150_000))
        req_tokens = int(opts.get("token_budget", cap) or cap)
        token_budget = min(max(0, req_tokens), cap)
        max_depth = 4
        max_iterations = 2
        wall_clock = 2400

    if runner_available is None:
        sandbox_backend = str(getattr(settings, "sandbox_backend", "") or "").lower()
        runner_url = getattr(settings, "runner_base_url", None)
        runner_available = sandbox_backend == "runner" and bool(runner_url)

    wants_repro = bool(opts.get("reproduce", True))
    reproduction_enabled = wants_repro and bool(runner_available)
    if wants_repro and not runner_available:
        notes.append("Runner unavailable: reproduction and differential confirmation disabled")

    wants_fixes = bool(opts.get("propose_fixes", True))
    max_hyp = int(opts.get("max_hypotheses", 30) or 30)

    return InvestigationPolicy(
        mode=clean_mode,
        llm_enabled=llm_enabled,
        reproduction_enabled=reproduction_enabled,
        propose_fixes=wants_fixes,
        max_hypotheses=max(1, min(200, max_hyp)),
        max_depth=max_depth,
        max_iterations=max_iterations,
        token_budget=token_budget,
        wall_clock_budget_s=wall_clock,
        stages=list(ALL_STAGE_ORDER),
        notes=notes,
    )
