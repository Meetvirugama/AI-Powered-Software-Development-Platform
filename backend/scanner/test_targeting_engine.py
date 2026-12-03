"""Deep TestTargetingEngine combining diff mapping, PageRank impact blast-radius, and framework planning."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ai.intelligence.impact import DependencyImpactAnalyzer, ImpactAnalysisReport
from ai.intelligence.models import RepositoryIntelligenceSnapshot
from scanner.diff_test_mapper import DiffTestMapper, TestCommandPlan, TestMappingEvidence


@dataclass
class TargetedTestSuitePlan:
    """Unified multi-framework targeted test execution plan derived from workspace changes."""

    changed_files: list[str]
    impacted_files: list[str] = field(default_factory=list)
    impact_risk_score: float = 0.0
    impact_report: ImpactAnalysisReport | None = None
    command_plans: list[TestCommandPlan] = field(default_factory=list)
    mapped_tests: list[str] = field(default_factory=list)
    evidence: list[TestMappingEvidence] = field(default_factory=list)


class TestTargetingEngine:
    """Computes bounded, impact-aware test plans across Python and JS/TS test suites."""

    def __init__(
        self,
        workspace_root: Path | str,
        *,
        intelligence_snapshot: RepositoryIntelligenceSnapshot | None = None,
        max_test_files: int = 25,
        max_impacted_files: int = 10,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.intelligence_snapshot = intelligence_snapshot
        self.max_test_files = max_test_files
        self.max_impacted_files = max_impacted_files

    def plan_for_changed_files(self, changed_files: Sequence[str]) -> TargetedTestSuitePlan:
        """Resolve changed + impacted downstream files into bounded framework test plans."""
        clean_changed = [str(f).replace("\\", "/").lstrip("/") for f in changed_files if str(f).strip()]
        if not clean_changed:
            return TargetedTestSuitePlan(changed_files=[])

        impact_report: ImpactAnalysisReport | None = None
        impacted_files: list[str] = []
        impact_risk = 0.0

        if self.intelligence_snapshot is not None:
            impact_report = DependencyImpactAnalyzer(self.intelligence_snapshot).analyze_impact(clean_changed)
            impacted_files = list(impact_report.high_importance_affected_files)
            impact_risk = float(impact_report.impact_risk_score)

        changed_set = set(clean_changed)
        extra_callers = [f for f in impacted_files if f not in changed_set][: self.max_impacted_files]
        expanded_files = clean_changed + extra_callers

        mapping = DiffTestMapper(self.workspace_root).map_changed_files(expanded_files)

        capped_plans: list[TestCommandPlan] = []
        capped_tests: list[str] = []
        remaining = self.max_test_files
        for plan in mapping.command_plans:
            if remaining <= 0:
                break
            subset = plan.test_files[:remaining]
            if not subset:
                continue
            remaining -= len(subset)
            capped_tests.extend(subset)
            if plan.framework == "pytest":
                args = subset
            elif plan.framework == "jest":
                args = ["test", "--", *subset]
            else:
                args = ["vitest", "run", *subset]
            capped_plans.append(
                TestCommandPlan(
                    framework=plan.framework,
                    command=plan.command,
                    arguments=args,
                    test_files=subset,
                    timeout_seconds=plan.timeout_seconds,
                )
            )

        return TargetedTestSuitePlan(
            changed_files=clean_changed,
            impacted_files=impacted_files,
            impact_risk_score=impact_risk,
            impact_report=impact_report,
            command_plans=capped_plans,
            mapped_tests=capped_tests,
            evidence=mapping.evidence,
        )
