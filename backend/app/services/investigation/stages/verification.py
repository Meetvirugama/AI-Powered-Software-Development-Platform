"""Deterministic verification mapping and legacy evidence-level derivation (§11.6)."""

from __future__ import annotations

from collections.abc import Sequence

from app.services.bug_validation_service import ValidationResult
from app.services.investigation.models import FindingClass, HypothesisState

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

_STRONG_STATIC_CATEGORIES = frozenset({"security", "secret", "secrets", "supply_chain", "configuration"})
_STRONG_PROVENANCE_TOKENS = ("taint", "semgrep", "gitleaks", "osv")


def legacy_evidence_level(verification_state: str | HypothesisState) -> str:
    """Map canonical verification state onto the backward-compatible legacy `evidence_level`."""
    state_str = (
        verification_state.value
        if isinstance(verification_state, HypothesisState)
        else str(verification_state or "").upper()
    )
    return _STATE_TO_LEGACY_EVIDENCE.get(state_str, "SUSPECTED")


class VerificationEngine:
    """Assign verification state and finding class using deterministic rules only."""

    @staticmethod
    def classify_finding(
        *,
        source_type: str,
        category: str,
        provenance: str | None = None,
    ) -> FindingClass:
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
        """Determine `(verification_state, finding_class, evidence_level)` for Quick scan findings.

        Invariant: synchronous static/AI findings NEVER return VERIFIED/REPRODUCED/PROVEN unless
        `reproduction_status == "REPRODUCED"` from an actual runtime execution.
        """
        finding_class = self.classify_finding(
            source_type=source_type,
            category=category,
            provenance=provenance,
        )

        if validation_result is not None and validation_result.is_refuted:
            state = HypothesisState.REFUTED
            return state, finding_class, legacy_evidence_level(state)

        if str(reproduction_status or "").upper() == "REPRODUCED":
            state = HypothesisState.REPRODUCED
            return state, finding_class, legacy_evidence_level(state)

        val_level = str(getattr(validation_result, "evidence_level", "") or "").upper()
        if val_level == "NEEDS_CONTEXT" or (
            is_uncertain and str(source_type or "").upper() == "AI" and not dependency_trace
        ):
            state = HypothesisState.NEEDS_CONTEXT
            return state, finding_class, legacy_evidence_level(state)

        prov_lower = str(provenance or "").lower()
        cat_lower = str(category or "").lower()
        src_upper = str(source_type or "").upper()
        has_strong_signal = (
            val_level in ("STRONG", "PROVEN")  # PROVEN from taint trace maps to SUPPORTED unless executed
            or src_upper == "COMBINED"
            or bool(dependency_trace)
            or (
                src_upper in ("STATIC", "COMBINED")
                and (
                    cat_lower in _STRONG_STATIC_CATEGORIES
                    or any(tok in prov_lower for tok in _STRONG_PROVENANCE_TOKENS)
                )
            )
        )
        if has_strong_signal:
            state = HypothesisState.SUPPORTED
            return state, finding_class, legacy_evidence_level(state)

        state = HypothesisState.DETECTED
        return state, finding_class, legacy_evidence_level(state)
