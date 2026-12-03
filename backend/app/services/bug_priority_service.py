"""Bug Priority Calculation Service.

Part of Phase 4: AI Investigation, Counterevidence Validation & Priority Scoring (task.md).
Implements the multi-factor priority formula:
P = 0.35S + 0.25R + 0.20E + 0.10B + 0.10C
where:
- S: Severity (0-100)
- R: Reachability (0-100)
- E: Exploitability (0-100)
- B: Blast Radius (0-100)
- C: Evidence Confidence (0-100)
Separates severity from evidence confidence so that critical suspicions
are prioritized for investigation without being mislabeled as confirmed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class PriorityBreakdown:
    """Detailed score breakdown for transparent ranking explanation."""
    priority_score: int
    severity_score: float
    reachability_score: float
    exploitability_score: float
    blast_radius_score: float
    confidence_score: float
    formula: str = "P = 0.35S + 0.25R + 0.20E + 0.10B + 0.10C"

    def to_dict(self) -> dict[str, Any]:
        return {
            "priority_score": self.priority_score,
            "severity_score": round(self.severity_score, 1),
            "reachability_score": round(self.reachability_score, 1),
            "exploitability_score": round(self.exploitability_score, 1),
            "blast_radius_score": round(self.blast_radius_score, 1),
            "confidence_score": round(self.confidence_score, 1),
            "formula": self.formula,
        }


class BugPriorityService:
    """Calculates multidimensional defect priority scores."""

    SEVERITY_WEIGHT = 0.35
    REACHABILITY_WEIGHT = 0.25
    EXPLOITABILITY_WEIGHT = 0.20
    BLAST_RADIUS_WEIGHT = 0.10
    CONFIDENCE_WEIGHT = 0.10

    SEVERITY_MAP = {
        "CRITICAL": 100.0,
        "HIGH": 75.0,
        "MEDIUM": 50.0,
        "LOW": 25.0,
        "INFO": 10.0,
    }

    CONFIDENCE_MAP = {
        "PROVEN": 100.0,
        "STRONG": 85.0,
        "high": 80.0,
        "SUSPECTED": 50.0,
        "medium": 50.0,
        "NEEDS_CONTEXT": 30.0,
        "low": 25.0,
        "REFUTED": 0.0,
    }

    def calculate_priority(
        self,
        *,
        severity: str,
        reachability: float | None = None,
        exploitability: float | None = None,
        blast_radius: float | None = None,
        confidence: str | None = None,
        evidence_level: str | None = None,
        has_callers: bool = False,
        is_security: bool = False,
        is_sanitized: bool = False,
        caller_count: int = 0,
    ) -> PriorityBreakdown:
        """Compute the weighted priority score normalized to [0, 100]."""
        # 1. Severity (S)
        sev_key = (severity or "MEDIUM").upper()
        s_score = self.SEVERITY_MAP.get(sev_key, 50.0)

        # 2. Reachability (R)
        if reachability is not None:
            r_score = float(max(0, min(100, reachability)))
        else:
            if caller_count > 5:
                r_score = 90.0
            elif caller_count > 0 or has_callers:
                r_score = 75.0
            else:
                r_score = 50.0

        # 3. Exploitability (E)
        if exploitability is not None:
            e_score = float(max(0, min(100, exploitability)))
        else:
            if is_security:
                e_score = 25.0 if is_sanitized else 90.0
            else:
                e_score = 60.0

        # 4. Blast Radius (B)
        if blast_radius is not None:
            b_score = float(max(0, min(100, blast_radius)))
        else:
            if caller_count >= 10:
                b_score = 100.0
            elif caller_count >= 5:
                b_score = 80.0
            elif caller_count >= 2:
                b_score = 50.0
            else:
                b_score = 30.0

        # 5. Evidence Confidence (C)
        if evidence_level and evidence_level in self.CONFIDENCE_MAP:
            c_score = self.CONFIDENCE_MAP[evidence_level]
        elif confidence and confidence in self.CONFIDENCE_MAP:
            c_score = self.CONFIDENCE_MAP[confidence]
        else:
            c_score = 50.0

        # Weighted composite score
        composite = (
            self.SEVERITY_WEIGHT * s_score
            + self.REACHABILITY_WEIGHT * r_score
            + self.EXPLOITABILITY_WEIGHT * e_score
            + self.BLAST_RADIUS_WEIGHT * b_score
            + self.CONFIDENCE_WEIGHT * c_score
        )

        final_score = int(round(max(0.0, min(100.0, composite))))

        return PriorityBreakdown(
            priority_score=final_score,
            severity_score=s_score,
            reachability_score=r_score,
            exploitability_score=e_score,
            blast_radius_score=b_score,
            confidence_score=c_score,
        )

    def calculate_from_evidence(
        self,
        *,
        severity: str,
        category: str,
        confidence_score: float,
        evidence_items: list[Any],
        blast_radius_count: int = 0,
    ) -> PriorityBreakdown:
        """Compute priority using typed investigation evidence (tests never alter Exploitability)."""
        sev_key = (severity or "MEDIUM").upper()
        s_score = self.SEVERITY_MAP.get(sev_key, 50.0)

        kinds = {str(getattr(e, "kind", "") or "").upper(): e for e in evidence_items}
        ep_items = [e for e in evidence_items if str(getattr(e, "kind", "") or "").upper() == "EXECUTION_PATH"]
        has_entry = any(bool((getattr(e, "payload", None) or {}).get("entry_point")) for e in ep_items)
        has_callers = any(bool((getattr(e, "payload", None) or {}).get("nodes")) for e in ep_items)

        if has_entry:
            r_score = 90.0
        elif "DEAD_CODE" in kinds:
            r_score = 30.0
        elif has_callers:
            r_score = 60.0
        else:
            r_score = 50.0

        cat_lower = (category or "").lower()
        is_sec = cat_lower in ("security", "secret", "secrets", "supply_chain")
        taint_items = [e for e in evidence_items if str(getattr(e, "kind", "") or "").upper() == "TAINT_FLOW"]
        has_unsanitized_taint = any(str(getattr(e, "polarity", "") or "").upper() == "SUPPORTS" for e in taint_items)
        has_sanitizer = "SANITIZER" in kinds
        if is_sec and has_unsanitized_taint:
            e_score = 90.0
        elif is_sec and not has_sanitizer:
            e_score = 60.0
        elif has_sanitizer:
            e_score = 40.0
        else:
            e_score = 50.0

        c_score = max(0.0, min(100.0, float(confidence_score) * 100.0))
        b_score = (
            100.0
            if blast_radius_count >= 10
            else 80.0
            if blast_radius_count >= 5
            else 50.0
            if blast_radius_count >= 2
            else 30.0
        )
        return self._finalize_custom_breakdown(
            s_score=s_score,
            r_score=r_score,
            e_score=e_score,
            b_score=b_score,
            c_score=c_score,
        )

    def _finalize_custom_breakdown(
        self, *, s_score: float, r_score: float, e_score: float, b_score: float, c_score: float
    ) -> PriorityBreakdown:
        composite = (
            self.SEVERITY_WEIGHT * s_score
            + self.REACHABILITY_WEIGHT * r_score
            + self.EXPLOITABILITY_WEIGHT * e_score
            + self.BLAST_RADIUS_WEIGHT * b_score
            + self.CONFIDENCE_WEIGHT * c_score
        )
        return PriorityBreakdown(
            priority_score=int(round(max(0.0, min(100.0, composite)))),
            severity_score=s_score,
            reachability_score=r_score,
            exploitability_score=e_score,
            blast_radius_score=b_score,
            confidence_score=c_score,
        )

