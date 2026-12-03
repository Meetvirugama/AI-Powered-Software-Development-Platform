"""Bug Validation and Counterevidence Verification Service.

Part of Phase 4: AI Investigation, Counterevidence Validation & Priority Scoring (task.md).
Implements independent counterevidence validation and assigns calibrated evidence levels:
- PROVEN: Confirmed by sandboxed execution / reproduction test (never static-only).
- STRONG: Deterministic rule or taint flow corroborated by reachability/trace with no decisive guard.
- SUSPECTED: Pattern hit or AI hypothesis without execution-path corroboration yet.
- NEEDS_CONTEXT: Missing imports, external framework, or unindexed callers.
- REFUTED: Mitigated by an enclosing defensive guard or sanitizer.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Sequence

logger = logging.getLogger(__name__)

_REACHABILITY_INDEPENDENT_CATEGORIES = frozenset({"secret", "secrets", "supply_chain", "configuration"})


@dataclass
class ValidationResult:
    """Outcome of counterevidence and guard validation."""
    evidence_level: str  # "PROVEN", "STRONG", "SUSPECTED", "NEEDS_CONTEXT", "REFUTED"
    is_refuted: bool
    counterevidence: list[str] = field(default_factory=list)
    confidence: str = "medium"  # "high", "medium", "low"
    reproduction_status: str = "NOT_TESTED"
    validation_notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_level": self.evidence_level,
            "is_refuted": self.is_refuted,
            "counterevidence": self.counterevidence,
            "confidence": self.confidence,
            "reproduction_status": self.reproduction_status,
            "validation_notes": self.validation_notes,
        }


class BugValidationService:
    """Validates bug candidates against defensive guards, tests, and counterevidence."""

    def __init__(self) -> None:
        pass

    def validate_candidate(
        self,
        *,
        title: str,
        category: str,
        evidence: str,
        source_type: str,
        rule_id: str | None = None,
        guards: Sequence[str] | None = None,
        sanitizers: Sequence[str] | None = None,
        associated_tests: Sequence[Any] | None = None,
        missing_context: Sequence[str] | None = None,
        has_dependency_trace: bool = False,
        reproduction_status: str = "NOT_TESTED",
    ) -> ValidationResult:
        """Evaluate candidate against counterevidence and assign evidence level."""
        guards = guards or []
        sanitizers = sanitizers or []
        associated_tests = associated_tests or []
        missing_context = missing_context or []

        counterevidence: list[str] = []
        cat_lower = (category or "").lower()
        title_lower = (title or "").lower()
        rule_upper = str(rule_id or "").upper()

        # 1. Check for protective defensive guards (try/except, mitigating None checks with early exit / is not None)
        # AST-NULL-001 specifically detects dereferences *inside* an `is None` branch, so bare header lines
        # extracted nearby must never refute it without dominator CFG analysis.
        _EARLY_EXIT_TOKENS = ("return", "raise", "continue", "break", "throw")
        _AFFIRMATIVE_SAFE_TOKENS = ("is not none", "!= none", "!== null", "!== undefined")
        for g in guards:
            g_lower = g.lower()
            if ("null" in cat_lower or "none" in title_lower) and rule_upper != "AST-NULL-001":
                has_null_cond = any(k in g_lower for k in ("is none", "is not none", "== null", "=== null", "if not"))
                is_mitigating = any(t in g_lower for t in _AFFIRMATIVE_SAFE_TOKENS) or any(
                    t in g_lower for t in _EARLY_EXIT_TOKENS
                )
                if has_null_cond and is_mitigating:
                    counterevidence.append(f"Defensive guard detected in scope: `{g[:80]}`")
            if "exception" in cat_lower or "unhandled" in title_lower:
                if any(k in g_lower for k in ("try:", "except", "catch")):
                    counterevidence.append(f"Enclosing try/except block handles potential exception: `{g[:80]}`")

        # 2. Check for data-flow sanitizers
        for s in sanitizers:
            counterevidence.append(f"Sanitizer or typecast applied before sink: `{s}`")

        # 3. Associated tests provide context, never counterevidence (D6 fix: tests do not sanitize bugs)
        test_note = ""
        if associated_tests:
            test_note = f" ({len(associated_tests)} related test(s) observed; not treated as mitigation)."

        # 4. Check for external/missing context dependency
        has_unindexed = len(missing_context) > 0

        # Refutation logic:
        # If defensive guard or sanitizer completely mitigates the candidate
        is_refuted = False
        if ("null" in cat_lower or "none" in title_lower) and any("guard detected" in c for c in counterevidence):
            is_refuted = True
        elif ("sql" in cat_lower or "injection" in title_lower) and sanitizers:
            is_refuted = True

        # Evidence level determination (§11.6 mapping: PROVEN strictly requires execution)
        is_reproduced = (reproduction_status or "").upper() == "REPRODUCED"
        reachability_independent = cat_lower in _REACHABILITY_INDEPENDENT_CATEGORIES
        if is_refuted:
            evidence_level = "REFUTED"
            confidence = "low"
            notes = "Counterevidence indicates existing guard or sanitizer protects against this defect."
        elif is_reproduced:
            evidence_level = "PROVEN"
            confidence = "high"
            notes = "Confirmed by reproducible execution evidence."
        elif has_unindexed and source_type == "AI":
            evidence_level = "NEEDS_CONTEXT"
            confidence = "low"
            notes = "External library or unindexed symbols prevent deterministic defect confirmation."
        elif (
            source_type in ("TAINT", "COMBINED")
            or (source_type == "AI" and has_dependency_trace)
            or (source_type == "STATIC" and (has_dependency_trace or reachability_independent))
        ):
            evidence_level = "STRONG"
            confidence = "high" if (source_type in ("STATIC", "TAINT", "COMBINED") and not counterevidence) else "medium"
            notes = (
                "Supported by deterministic static/taint analysis and reachability context without mitigating guard."
            )
        elif source_type == "STATIC":
            evidence_level = "SUSPECTED"
            confidence = "high" if not counterevidence else "medium"
            notes = "Detected by static rule; execution path and runtime reproduction not yet verified."
        else:
            evidence_level = "SUSPECTED"
            confidence = "medium"
            notes = "Heuristic AI finding requiring runtime or context verification."

        return ValidationResult(
            evidence_level=evidence_level,
            is_refuted=is_refuted,
            counterevidence=counterevidence,
            confidence=confidence,
            reproduction_status=reproduction_status,
            validation_notes=f"{notes}{test_note}",
        )

