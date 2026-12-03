"""Deterministic verification engine, state transitions (V-01..V-12), and logit confidence (§11)."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
import math
from typing import Any

from app.services.bug_priority_service import BugPriorityService
from app.services.bug_validation_service import ValidationResult
from app.services.investigation.models import FindingClass, HypothesisState, StageResult, StageStatus

_STATE_TO_LEGACY_EVIDENCE: dict[str, str] = {
    HypothesisState.VERIFIED.value: "PROVEN",
    HypothesisState.REPRODUCED.value: "PROVEN",
    HypothesisState.SUPPORTED.value: "STRONG",
    HypothesisState.DETECTED.value: "SUSPECTED",
    HypothesisState.INVESTIGATING.value: "SUSPECTED",
    HypothesisState.INCONCLUSIVE.value: "SUSPECTED",
    HypothesisState.NEEDS_CONTEXT.value: "NEEDS_CONTEXT",
    HypothesisState.REFUTED.value: "REFUTED",
}

_STRONG_STATIC_CATEGORIES = frozenset({"security", "secret", "secrets", "supply_chain", "configuration", "insecure_config"})
_REACHABILITY_INDEP_CATEGORIES = frozenset({"secret", "secrets", "supply_chain", "configuration", "insecure_config"})
_STRONG_PROVENANCE_TOKENS = ("taint", "semgrep", "gitleaks", "osv")
_TIER_PRIORS = {"HIGH": 0.80, "MEDIUM": 0.50, "LOW": 0.20, "LLM": 0.15}
_TERMINAL_STATES = frozenset({
    HypothesisState.VERIFIED.value,
    HypothesisState.REFUTED.value,
    HypothesisState.INCONCLUSIVE.value,
})


class InvariantViolation(RuntimeError):
    """Raised if code attempts an illegal hypothesis transition without required runtime proof (T27)."""


@dataclass(frozen=True)
class TransitionDecision:
    from_state: str
    to_state: str
    rule_id: str
    evidence_ids: list[str]
    actor: str = "engine"


def legacy_evidence_level(verification_state: str | HypothesisState) -> str:
    """Map canonical verification state onto the backward-compatible legacy `evidence_level`."""
    state_str = (
        verification_state.value
        if isinstance(verification_state, HypothesisState)
        else str(verification_state or "").upper()
    )
    return _STATE_TO_LEGACY_EVIDENCE.get(state_str, "SUSPECTED")


def compute_logit_confidence(precision_tier: str, evidence_items: Sequence[Any]) -> float:
    """Compute calibrated confidence `sigmoid(logit(p0) + sum(weights))` (§11.5)."""
    p0 = _TIER_PRIORS.get((precision_tier or "MEDIUM").upper(), 0.50)
    logit = math.log(p0 / (1.0 - p0))
    seen_producers: set[str] = set()
    llm_delta = 0.0

    for ev in evidence_items:
        kind = str(getattr(ev, "kind", "") or "").upper()
        pol = str(getattr(ev, "polarity", "") or "").upper()
        payload = getattr(ev, "payload", None) or {}
        prod = str(getattr(ev, "producer", "") or "")

        if kind == "TAINT_FLOW" and pol == "SUPPORTS":
            logit += 1.2
        elif kind == "EXECUTION_PATH" and payload.get("entry_point"):
            comp = float(payload.get("completeness", 1.0) or 1.0)
            logit += 0.8 * max(0.0, min(1.0, comp))
        elif kind == "STATIC_RULE_MATCH":
            if prod and prod in seen_producers:
                continue
            if seen_producers:
                logit += 0.5
            seen_producers.add(prod)
        elif kind == "GUARD" and payload.get("dominance") == "SOME_PATHS":
            logit -= 0.4
        elif kind == "CALLER_CONTEXT" and pol == "CONTRADICTS":
            logit -= 1.0
        elif kind == "TEST_RESULT" and pol == "CONTRADICTS":
            logit -= 0.6
        elif kind == "DEAD_CODE":
            logit -= 0.8
        elif kind == "REPRODUCTION" and pol == "SUPPORTS":
            logit += 3.0
        elif kind == "DIFFERENTIAL" and pol == "SUPPORTS":
            logit += 2.0
        elif kind == "LLM_ASSESSMENT":
            w = float(getattr(ev, "weight", 0.0) or 0.0)
            llm_delta = max(-0.2, min(0.2, llm_delta + w))

    logit += llm_delta
    return round(1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, logit)))), 4)


class VerificationEngine:
    """Assign verification state and finding class using deterministic rules only."""

    @staticmethod
    def classify_finding(*, source_type: str, category: str, provenance: str | None = None) -> FindingClass:
        src = str(source_type or "").upper()
        if src == "AI":
            return FindingClass.HYPOTHESIS
        cat = str(category or "").lower()
        prov = str(provenance or "").lower()
        if cat in _STRONG_STATIC_CATEGORIES or any(tok in prov for tok in _STRONG_PROVENANCE_TOKENS):
            return FindingClass.STATIC_VULN
        return FindingClass.PATTERN

    def evaluate_static(
        self,
        *,
        source_type: str,
        category: str,
        validation_result: ValidationResult | None = None,
        dependency_trace: Sequence[str] = (),
        reproduction_status: str = "NOT_TESTED",
        provenance: str | None = None,
        is_uncertain: bool = False,
    ) -> tuple[HypothesisState, FindingClass, str]:
        """Determine `(verification_state, finding_class, evidence_level)` for Quick scan findings."""
        finding_class = self.classify_finding(source_type=source_type, category=category, provenance=provenance)

        if validation_result is not None and validation_result.is_refuted:
            return HypothesisState.REFUTED, finding_class, legacy_evidence_level(HypothesisState.REFUTED)
        if str(reproduction_status or "").upper() == "REPRODUCED":
            return HypothesisState.REPRODUCED, finding_class, legacy_evidence_level(HypothesisState.REPRODUCED)

        val_level = str(getattr(validation_result, "evidence_level", "") or "").upper()
        if val_level == "NEEDS_CONTEXT" or (
            is_uncertain and str(source_type or "").upper() == "AI" and not dependency_trace
        ):
            return HypothesisState.NEEDS_CONTEXT, finding_class, legacy_evidence_level(HypothesisState.NEEDS_CONTEXT)

        prov_lower = str(provenance or "").lower()
        cat_lower = str(category or "").lower()
        src_upper = str(source_type or "").upper()
        has_strong_signal = (
            val_level in ("STRONG", "PROVEN")
            or src_upper == "COMBINED"
            or bool(dependency_trace)
            or (
                src_upper in ("STATIC", "COMBINED")
                and (cat_lower in _STRONG_STATIC_CATEGORIES or any(tok in prov_lower for tok in _STRONG_PROVENANCE_TOKENS))
            )
        )
        state = HypothesisState.SUPPORTED if has_strong_signal else HypothesisState.DETECTED
        return state, finding_class, legacy_evidence_level(state)

    @staticmethod
    def assert_target_state_invariant(target_state: str, evidence_items: Sequence[Any]) -> None:
        """Enforce hard §11.4 runtime invariants (T27)."""
        st = str(target_state or "").upper()
        if st == HypothesisState.VERIFIED.value:
            has_diff = any(
                str(getattr(e, "kind", "")).upper() == "DIFFERENTIAL"
                and str(getattr(e, "polarity", "")).upper() == "SUPPORTS"
                and bool(getattr(e, "deterministic", False))
                and "runner" in str(getattr(e, "producer", "")).lower()
                for e in evidence_items
            )
            if not has_diff:
                raise InvariantViolation("Cannot transition to VERIFIED without deterministic runner DIFFERENTIAL evidence.")
        elif st == HypothesisState.REPRODUCED.value:
            has_repro = any(
                str(getattr(e, "kind", "")).upper() == "REPRODUCTION"
                and str(getattr(e, "polarity", "")).upper() == "SUPPORTS"
                and "runner" in str(getattr(e, "producer", "")).lower()
                for e in evidence_items
            )
            if not has_repro:
                raise InvariantViolation("Cannot transition to REPRODUCED without runner REPRODUCTION evidence.")

    def apply(
        self,
        hypothesis: Any,
        evidence_items: Sequence[Any],
        *,
        requested_target: str | None = None,
        begin_investigation: bool = False,
        budget_exhausted: bool = False,
        prior_refuted: Any = None,
        actor: str = "engine",
    ) -> TransitionDecision | None:
        """Pure state-transition rule evaluator implementing V-01..V-12."""
        if requested_target is not None:
            self.assert_target_state_invariant(requested_target, evidence_items)

        cur_state = str(getattr(hypothesis, "state", HypothesisState.DETECTED.value) or HypothesisState.DETECTED.value)
        ev_ids = [str(getattr(e, "id", "")) for e in evidence_items if getattr(e, "id", None) is not None]

        # V-11: Human false-positive feedback takes immediate precedence
        human_fp = [
            e
            for e in evidence_items
            if str(getattr(e, "kind", "")).upper() == "HUMAN_FEEDBACK"
            and str((getattr(e, "payload", None) or {}).get("verdict", "")).upper() == "FALSE_POSITIVE"
        ]
        if human_fp and cur_state != HypothesisState.REFUTED.value:
            return TransitionDecision(
                from_state=cur_state,
                to_state=HypothesisState.REFUTED.value,
                rule_id="V-11",
                evidence_ids=[str(getattr(e, "id", "")) for e in human_fp if getattr(e, "id", None)],
                actor="user",
            )

        # V-12: Reopen across runs when code changed (evidence_hash differs)
        if (
            prior_refuted is not None
            and cur_state in (HypothesisState.REFUTED.value, HypothesisState.INCONCLUSIVE.value)
            and getattr(prior_refuted, "evidence_hash", None) != getattr(hypothesis, "evidence_hash", None)
        ):
            return TransitionDecision(
                from_state=cur_state,
                to_state=HypothesisState.DETECTED.value,
                rule_id="V-12",
                evidence_ids=ev_ids,
                actor=actor,
            )

        # V-01: Enter INVESTIGATING when selected for evidence collection
        if begin_investigation and cur_state == HypothesisState.DETECTED.value:
            return TransitionDecision(
                from_state=cur_state,
                to_state=HypothesisState.INVESTIGATING.value,
                rule_id="V-01",
                evidence_ids=ev_ids,
                actor=actor,
            )

        # V-10: Budget / wall clock exhausted before completion
        if budget_exhausted and cur_state not in _TERMINAL_STATES:
            return TransitionDecision(
                from_state=cur_state,
                to_state=HypothesisState.INCONCLUSIVE.value,
                rule_id="V-10",
                evidence_ids=ev_ids,
                actor=actor,
            )

        # Evaluate static/path evidence when INVESTIGATING
        if cur_state == HypothesisState.INVESTIGATING.value:
            decisive_contra = [
                e
                for e in evidence_items
                if str(getattr(e, "polarity", "")).upper() == "CONTRADICTS"
                and bool(getattr(e, "decisive", False))
                and bool(getattr(e, "deterministic", False))
            ]
            # V-02: Guard ALL_PATHS / neutralizing Sanitizer / matching-hash prior FALSE_POSITIVE
            if decisive_contra:
                return TransitionDecision(
                    from_state=cur_state,
                    to_state=HypothesisState.REFUTED.value,
                    rule_id="V-02",
                    evidence_ids=[str(getattr(e, "id", "")) for e in decisive_contra if getattr(e, "id", None)],
                    actor=actor,
                )

            det_supports = [
                e
                for e in evidence_items
                if bool(getattr(e, "deterministic", False))
                and str(getattr(e, "polarity", "")).upper() == "SUPPORTS"
                and str(getattr(e, "kind", "")).upper() in ("STATIC_RULE_MATCH", "TAINT_FLOW")
            ]
            missing_ctx = [e for e in evidence_items if str(getattr(e, "kind", "")).upper() == "MISSING_CONTEXT"]

            # V-03: No deterministic support + missing context
            if not det_supports and missing_ctx:
                return TransitionDecision(
                    from_state=cur_state,
                    to_state=HypothesisState.NEEDS_CONTEXT.value,
                    rule_id="V-03",
                    evidence_ids=[str(getattr(e, "id", "")) for e in missing_ctx if getattr(e, "id", None)],
                    actor=actor,
                )

            # V-04: Strong static/taint support + entry-point reachability (or reachability-independent category)
            high_or_med_static = any(
                (str(getattr(e, "kind", "")).upper() == "TAINT_FLOW")
                or (str((getattr(e, "payload", None) or {}).get("precision_tier", "MEDIUM")).upper() in ("HIGH", "MEDIUM"))
                for e in det_supports
            )
            cat_lower = str(getattr(hypothesis, "category", "") or "").lower()
            has_ep = any(
                str(getattr(e, "kind", "")).upper() == "EXECUTION_PATH"
                and bool((getattr(e, "payload", None) or {}).get("entry_point"))
                for e in evidence_items
            )
            if det_supports and high_or_med_static and (has_ep or cat_lower in _REACHABILITY_INDEP_CATEGORIES):
                return TransitionDecision(
                    from_state=cur_state,
                    to_state=HypothesisState.SUPPORTED.value,
                    rule_id="V-04",
                    evidence_ids=ev_ids,
                    actor=actor,
                )

            # V-05: Fallback to DETECTED (low precision or uncorroborated)
            return TransitionDecision(
                from_state=cur_state,
                to_state=HypothesisState.DETECTED.value,
                rule_id="V-05",
                evidence_ids=ev_ids,
                actor=actor,
            )

        return None


async def run_verify_static_stage(ctx: Any, _policy: Any) -> StageResult:
    """Evaluate all investigation hypotheses via VerificationEngine (V-01..V-05), logit confidence, and priority."""
    from app.repositories.investigation_repository import InvestigationRepository
    from scanner.rule_registry import RuleRegistry

    def _verify_sync() -> dict[str, int]:
        engine = VerificationEngine()
        prio_svc = BugPriorityService()
        registry = RuleRegistry.get_instance()
        counts = {"evaluated": 0, "supported": 0, "refuted": 0, "needs_context": 0, "detected": 0}

        with ctx.session_factory() as session:
            inv_repo = InvestigationRepository(session)
            hyps = inv_repo.list_hypotheses(ctx.investigation_id, include_refuted=True)
            for hyp in hyps:
                evs = inv_repo.list_evidence(hyp.id)
                if hyp.state == HypothesisState.DETECTED.value:
                    t1 = engine.apply(hyp, evs, begin_investigation=True)
                    if t1 is not None:
                        hyp.state = t1.to_state
                        inv_repo.record_transition(
                            hypothesis_id=hyp.id,
                            from_state=t1.from_state,
                            to_state=t1.to_state,
                            rule_id=t1.rule_id,
                            evidence_ids=t1.evidence_ids,
                            actor=t1.actor,
                        )
                t2 = engine.apply(hyp, evs)
                if t2 is not None:
                    hyp.state = t2.to_state
                    inv_repo.record_transition(
                        hypothesis_id=hyp.id,
                        from_state=t2.from_state,
                        to_state=t2.to_state,
                        rule_id=t2.rule_id,
                        evidence_ids=t2.evidence_ids,
                        actor=t2.actor,
                    )

                tier = "LLM" if hyp.origin == "LLM" else registry.get_rule_profile(hyp.rule_family, hyp.category)["precision_tier"]
                hyp.confidence = compute_logit_confidence(tier, evs)
                pb = prio_svc.calculate_from_evidence(
                    severity=hyp.severity,
                    category=hyp.category,
                    confidence_score=hyp.confidence,
                    evidence_items=evs,
                )
                hyp.priority_score = pb.priority_score
                counts["evaluated"] += 1
                counts[hyp.state.lower()] = counts.get(hyp.state.lower(), 0) + 1
            session.commit()
        return counts

    summary = await asyncio.to_thread(_verify_sync)
    return StageResult(status=StageStatus.SUCCEEDED, output=summary, metrics=summary)
