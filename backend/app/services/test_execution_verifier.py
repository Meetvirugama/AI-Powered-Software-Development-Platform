"""Execution-and-Filter Pipeline for Test Generation Verification.

Owner: Antigravity Test Engineering Team
Reference: task.md §4 (Execution-Verified Test Generation), §4.2 (5-Stage Pipeline)

Pipeline Stages:
Stage 1: Static Validation (Syntax, imports, protected-file guards, safety policy)
Stage 2: Sandbox Execution (Isolated temporary workspace provisioned via WorkspaceManager)
Stage 3: Stability Validation (3 consecutive runs to guarantee non-flakiness)
Stage 4: Coverage Validation (Baseline vs post-gen coverage delta and attribution)
Stage 4c: Mutation Scoring (bounded; Python targets whose tests passed 3/3 runs)
Stage 5: Final Classification:
  - VERIFIED: All static, execution, 3/3 stability, and coverage attribution checks pass.
  - UNVERIFIED: Statically valid, but fails execution, is flaky (2/3), or adds zero coverage.
  - REJECTED: Safety policy violation, protected file overwrite, or dangerous tokens.
  - EXECUTION_ERROR: Sandbox or infrastructure failure prevented reliable execution.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.core.secret_redaction import redact
from app.schemas.analysis import (
    CoverageReport,
    IterationReport,
    IterationRound,
    StabilityReport,
    TestGenerationResult,
    TestQualityReport,
    TestVerificationStatus,
)
from app.schemas.workspace import (
    TestOutcomeStatus,
    WorkspaceCreateRequest,
    WorkspaceTestExecutionRequest,
)
from app.services.test_mutation_service import MutationTestingService
from app.services.test_coverage_service import TestCoverageService
from app.services.test_iteration_service import TestIterationOrchestrator
from app.services.test_stability_service import TestStabilityValidator
from sandbox.workspace_manager import WorkspaceManager

logger = logging.getLogger(__name__)

# Mutation scoring re-runs the suite once per mutant, so it is bounded: a few
# mutants with a short per-run timeout keeps the request within ~2 minutes.
MAX_MUTANTS_PER_REQUEST = 8
MUTANT_RUN_TIMEOUT_SECONDS = 20
_MUTATION_FRAMEWORKS = frozenset({"pytest", "unittest"})


class TestExecutionVerifier:
    """Coordinates sandbox execution, stability runs, and coverage attribution."""

    __test__ = False

    def __init__(
        self,
        workspace_manager: WorkspaceManager | None = None,
        stability_validator: TestStabilityValidator | None = None,
        coverage_service: TestCoverageService | None = None,
        iteration_orchestrator: TestIterationOrchestrator | None = None,
        mutation_service: MutationTestingService | None = None,
    ) -> None:
        self._workspace_manager = workspace_manager or WorkspaceManager()
        self._stability_validator = stability_validator or TestStabilityValidator()
        self._coverage_service = coverage_service or TestCoverageService(
            command_runner=self._workspace_manager.command_runner
        )
        self._iteration_orchestrator = iteration_orchestrator or TestIterationOrchestrator()
        self._mutation_service = mutation_service or MutationTestingService()

    def _score_mutations(
        self,
        *,
        ws_root: Path,
        target_full_path: Path,
        target_source_code: str,
        test_path: str,
        framework: str,
        task_id: str,
    ) -> tuple[float | None, str]:
        """Runs the generated tests against a few AST mutants of the target.

        A mutant is *killed* when the suite fails on it. The score (killed /
        total) shows whether the tests check behaviour or merely execute code:
        a suite that passes with 100% coverage but kills no mutants asserts
        nothing useful. The original target is always restored afterwards.
        """
        mutants = self._mutation_service.generate_mutants(
            target_source_code, max_mutants=MAX_MUTANTS_PER_REQUEST
        )
        if not mutants:
            return None, "Mutation scoring skipped: no mutable operators found in the target."

        test_runner = self._workspace_manager.test_runner

        def run_against(mutant_source: str) -> tuple[bool, str | None]:
            target_full_path.write_text(mutant_source, encoding="utf-8")
            exec_res = test_runner.run_tests(
                workspace_root=ws_root,
                request=WorkspaceTestExecutionRequest(
                    task_id=f"{task_id}-mut",
                    test_path=test_path,
                    framework=framework,
                    timeout_seconds=MUTANT_RUN_TIMEOUT_SECONDS,
                ),
            )
            passed = exec_res.status == TestOutcomeStatus.PASSED and exec_res.failed_count == 0
            return passed, None

        try:
            report = self._mutation_service.evaluate_mutants(mutants, run_against)
        finally:
            target_full_path.write_text(target_source_code, encoding="utf-8")

        note = (
            f"Mutation score {report.mutation_score:.0f}%: generated tests caught "
            f"{report.killed_mutants}/{report.total_mutants} injected defects"
        )
        if report.survived_mutants:
            survived = [m for m in report.mutants if m.status == "SURVIVED"][:3]
            note += "; missed e.g. " + ", ".join(
                f"L{m.line_number} `{m.original_code}` -> `{m.mutated_code}`" for m in survived
            )
        return report.mutation_score, redact(note + ".")

    @staticmethod
    def _check_safety_policy(test_content: str, proposed_test_path: str = "") -> list[str]:
        """Inspect generated test code for dangerous execution or filesystem primitives before sandbox runs."""
        import ast
        import re

        violations: list[str] = []
        norm_path = (proposed_test_path or "").replace("\\", "/").strip("/")
        if norm_path:
            base_name = norm_path.rsplit("/", 1)[-1].lower()
            if base_name in {
                "pyproject.toml",
                "setup.py",
                "package.json",
                "dockerfile",
                ".env",
                "requirements.txt",
            }:
                violations.append(
                    f"Safety policy violation: proposed_test_path '{proposed_test_path}' targets a protected project file."
                )

        content = test_content or ""
        dangerous_patterns = (
            (r"\bos\s*\.\s*(?:system|popen|spawn[lv]?[pe]?|exec[lv]?[pe]?|remove|unlink|rmdir)\s*\(", "os command/file destruction call"),
            (r"\bsubprocess\s*\.\s*(?:run|Popen|call|check_output|check_call)\s*\(", "subprocess execution call"),
            (r"\bshutil\s*\.\s*rmtree\s*\(", "shutil.rmtree call"),
            # (?<![\w.]) so method calls such as ``model.eval()`` or
            # ``cursor.exec(...)`` are not mistaken for the eval/exec builtins.
            (r"(?<![\w.])(?:eval|exec|__import__)\s*\(", "dynamic code execution primitive"),
            (r"\bpty\s*\.\s*spawn\s*\(", "pty.spawn call"),
        )
        for pattern, label in dangerous_patterns:
            if re.search(pattern, content):
                violations.append(f"Safety policy violation: forbidden {label} detected in generated test code.")

        try:
            tree = ast.parse(content)
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec", "__import__", "compile"}:
                        msg = f"Safety policy violation: forbidden builtin '{node.func.id}()' in AST."
                        if msg not in violations:
                            violations.append(msg)
        except SyntaxError:
            pass

        return violations

    def verify_generated_test(
        self,
        *,
        result: TestGenerationResult,
        target_path: str,
        target_source_code: str,
        repository_id: str,
        base_revision: str | None = None,
        repository_root: Path | None = None,
        existing_files: dict[str, str] | None = None,
        timeout_seconds: int = 45,
    ) -> TestGenerationResult:
        """Run the complete 5-stage execution and verification pipeline."""
        reasons: list[str] = []
        raw_logs: list[str] = []

        # -------------------------------------------------------------------
        # Stage 1: Static Validation & Safety Policy Check
        # -------------------------------------------------------------------
        safety_violations = self._check_safety_policy(result.test_content, result.proposed_test_path)
        if safety_violations:
            reasons.extend(safety_violations)
            return result.model_copy(
                update={
                    "verification_status": "REJECTED",
                    "verification_reasons": reasons,
                    "execution_attempted": False,
                    "execution_status": "NOT_EXECUTED",
                    "iteration_report": IterationReport(
                        total_rounds=1,
                        rounds=[],
                        stopping_reason="Safety policy violation; execution rejected.",
                        final_coverage_achieved=None,
                    ),
                }
            )

        if not result.syntax_valid:
            reasons.append(
                f"Static validation failed: {'; '.join(result.validation_errors) or 'Syntax error'}"
            )
            return result.model_copy(
                update={
                    "verification_status": "UNVERIFIED",
                    "verification_reasons": reasons,
                    "execution_status": "NOT_EXECUTED",
                    "iteration_report": IterationReport(
                        total_rounds=1,
                        rounds=[],
                        stopping_reason="Static validation failed; execution skipped.",
                        final_coverage_achieved=None,
                    ),
                }
            )

        task_id = f"test-verify-{uuid4().hex[:10]}"
        ws_meta = None

        try:
            # ---------------------------------------------------------------
            # Stage 2: Sandbox Provisioning
            # ---------------------------------------------------------------
            effective_revision = (
                base_revision
                if (
                    base_revision
                    and len(base_revision) in (7, 40, 64)
                    and all(c in "0123456789abcdefABCDEF" for c in base_revision)
                )
                else "0123456789abcdef0123456789abcdef01234567"
            )
            try:
                ws_meta = self._workspace_manager.create_workspace(
                    WorkspaceCreateRequest(
                        task_id=task_id,
                        repository_id=repository_id,
                        base_revision=effective_revision,
                        repository_root=str(repository_root) if repository_root else None,
                        isolation_type="directory_copy",
                    )
                )
            except Exception as ws_err:  # noqa: BLE001
                logger.error(f"Sandbox provisioning failed for task '{task_id}': {ws_err}")
                reasons.append(f"Infrastructure error: Unable to provision isolated sandbox workspace: {ws_err}")
                return result.model_copy(
                    update={
                        "verification_status": "EXECUTION_ERROR",
                        "verification_reasons": reasons,
                        "execution_status": "INFRASTRUCTURE_ERROR",
                        "iteration_report": IterationReport(
                            total_rounds=1,
                            rounds=[],
                            stopping_reason=f"Infrastructure error: {ws_err}",
                            final_coverage_achieved=None,
                        ),
                    }
                )

            ws_root = Path(ws_meta.workspace_path).resolve()

            def _resolve_safe_ws_file(rel_path: str) -> Path:
                raw_str = (rel_path or "").strip()
                if not raw_str:
                    raise ValueError("Empty workspace file path is not allowed.")
                p_rel = Path(raw_str)
                if p_rel.is_absolute() or ".." in p_rel.parts:
                    raise ValueError(f"Unsafe path '{rel_path}' escapes workspace boundary.")
                cand = ws_root / p_rel
                if cand.is_symlink() or cand.parent.is_symlink():
                    raise ValueError(f"Symlink path '{rel_path}' is prohibited in sandbox verification.")
                resolved_cand = cand.resolve()
                if not resolved_cand.is_relative_to(ws_root):
                    raise ValueError(f"Resolved path '{rel_path}' escapes workspace root.")
                return resolved_cand

            # Populate workspace files with strict path containment
            try:
                target_full_path = _resolve_safe_ws_file(target_path)
                test_full_path = _resolve_safe_ws_file(result.proposed_test_path)
                resolved_existing: list[tuple[Path, str]] = []
                if existing_files:
                    for rel_p, content in existing_files.items():
                        resolved_existing.append((_resolve_safe_ws_file(rel_p), content))
            except ValueError as path_err:
                reasons.append(f"Safety policy violation: {path_err}")
                return result.model_copy(
                    update={
                        "verification_status": "REJECTED",
                        "verification_reasons": reasons,
                        "execution_attempted": False,
                        "execution_status": "NOT_EXECUTED",
                        "iteration_report": IterationReport(
                            total_rounds=1,
                            rounds=[],
                            stopping_reason=f"Safety policy violation: {path_err}",
                            final_coverage_achieved=None,
                        ),
                    }
                )

            # 1. Write target source file
            target_full_path.parent.mkdir(parents=True, exist_ok=True)
            target_full_path.write_text(target_source_code, encoding="utf-8")

            # 2. Write existing mock or dependency files if provided
            for fp, content in resolved_existing:
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text(content, encoding="utf-8")

            # ---------------------------------------------------------------
            # Stage 4a: Baseline Coverage Measurement
            # ---------------------------------------------------------------
            baseline_cov = self._coverage_service.measure_coverage(
                workspace_root=ws_root,
                target_file=target_path,
                framework=result.detected_framework,
                test_path=None,
            )

            # Write generated test code to proposed_test_path
            test_full_path.parent.mkdir(parents=True, exist_ok=True)
            test_full_path.write_text(result.test_content, encoding="utf-8")

            # ---------------------------------------------------------------
            # Stage 3: Stability Validation (3 consecutive runs)
            # ---------------------------------------------------------------
            stability_report: StabilityReport = self._stability_validator.validate_with_sandbox_test_runner(
                test_runner=self._workspace_manager.test_runner,
                workspace_root=ws_root,
                test_path=result.proposed_test_path,
                framework=result.detected_framework,
                task_id=task_id,
                timeout_seconds=timeout_seconds,
            )

            # Record raw output from first run
            exec_summary: dict[str, Any] = {
                "total_runs": stability_report.total_runs,
                "passed_runs": stability_report.passed_runs,
                "classification": stability_report.classification,
                "is_stable": stability_report.is_stable,
            }

            for r in stability_report.runs:
                raw_logs.append(
                    f"Run {r.run_number}: {'PASSED' if r.passed else 'FAILED'} (exit={r.exit_code}, {r.duration_seconds}s)"
                )
                if r.error_message:
                    raw_logs.append(f"  Error: {r.error_message}")

            # ---------------------------------------------------------------
            # Stage 4b: Post-Generation Coverage Measurement
            # ---------------------------------------------------------------
            post_gen_cov = self._coverage_service.measure_coverage(
                workspace_root=ws_root,
                target_file=target_path,
                framework=result.detected_framework,
                test_path=result.proposed_test_path,
            )

            cov_report: CoverageReport = self._coverage_service.calculate_coverage_gain(
                baseline=baseline_cov,
                post_generation=post_gen_cov,
                target_file=target_path,
            )

            # ---------------------------------------------------------------
            # Stage 5: Final Classification
            # ---------------------------------------------------------------
            execution_attempted = True
            first_run = stability_report.runs[0] if stability_report.runs else None
            execution_status = "PASSED" if (first_run and first_run.passed) else "FAILED"

            if stability_report.classification == "STABLE":
                # Check coverage attribution
                if cov_report.collection_status == "SUCCESS":
                    if cov_report.coverage_attributable_to_generated_tests:
                        final_status: TestVerificationStatus = "VERIFIED"
                        reasons.append("Static validation passed, 3/3 stability runs passed, and coverage gained.")
                    else:
                        final_status = "UNVERIFIED"
                        reasons.append("Test executed cleanly across 3 runs, but produced 0% coverage gain on target file.")
                elif cov_report.collection_status == "NOT_CONFIGURED":
                    final_status = "UNVERIFIED"
                    reasons.append(
                        "Static validation and 3/3 stability runs passed, but coverage could not be measured (coverage tool not configured)."
                    )
                else:
                    final_status = "UNVERIFIED"
                    reasons.append(f"Coverage collection failed: {'; '.join(cov_report.warnings)}")
            elif stability_report.classification == "UNSTABLE":
                final_status = "UNVERIFIED"
                reasons.append(
                    f"Test exhibited flakiness: passed {stability_report.passed_runs}/{stability_report.total_runs} stability runs."
                )
            else:
                final_status = "UNVERIFIED"
                reasons.append(
                    f"Test execution failed ({stability_report.passed_runs}/{stability_report.total_runs} passed). "
                    f"First run error: {first_run.error_message if first_run else 'Execution error'}"
                )

            # ---------------------------------------------------------------
            # Stage 4c: Mutation Scoring (only meaningful for a passing suite)
            # ---------------------------------------------------------------
            quality_report = result.quality_report
            if (
                stability_report.classification == "STABLE"
                and result.detected_framework in _MUTATION_FRAMEWORKS
                and target_path.endswith(".py")
            ):
                try:
                    score, note = self._score_mutations(
                        ws_root=ws_root,
                        target_full_path=target_full_path,
                        target_source_code=target_source_code,
                        test_path=result.proposed_test_path,
                        framework=result.detected_framework,
                        task_id=task_id,
                    )
                except Exception as mut_err:  # noqa: BLE001
                    score, note = None, f"Mutation scoring could not run: {redact(str(mut_err))}"
                base = quality_report or TestQualityReport()
                notes = list(base.summary_notes)
                if score is not None:
                    # A measured score replaces the requirement-based estimate.
                    notes = [n for n in notes if not n.startswith("Mutation score is an estimate")]
                quality_report = base.model_copy(
                    update={
                        "mutation_score_percent": score if score is not None else base.mutation_score_percent,
                        "summary_notes": [*notes, note],
                    }
                )
                raw_logs.append(note)

            uncovered = getattr(post_gen_cov, "uncovered_lines", [])
            cov_val = cov_report.final_line_coverage if cov_report else None
            prev_cov = cov_report.baseline_line_coverage if cov_report else None
            should_cont, stop_reason = self._iteration_orchestrator.should_continue_iteration(
                current_round=1,
                prev_coverage=prev_cov,
                new_coverage=cov_val,
                uncovered_lines=uncovered,
            )
            iter_report = IterationReport(
                total_rounds=1,
                rounds=[
                    IterationRound(
                        round_number=1,
                        tests_added=len(result.covered_scenarios),
                        line_coverage_after=cov_val,
                    )
                ],
                stopping_reason=stop_reason,
                final_coverage_achieved=cov_val,
            )

            return result.model_copy(
                update={
                    "verification_status": final_status,
                    "verification_reasons": reasons,
                    "stability_report": stability_report,
                    "coverage_report": cov_report,
                    "iteration_report": iter_report,
                    "execution_attempted": execution_attempted,
                    "execution_status": execution_status,
                    "execution_summary": exec_summary,
                    "raw_execution_output": redact("\n".join(raw_logs)),
                    "quality_report": quality_report,
                }
            )

        finally:
            # Safe cleanup of temporary workspace
            if ws_meta:
                try:
                    self._workspace_manager.cleanup_workspace(task_id, force=True)
                except Exception as clean_err:  # noqa: BLE001
                    logger.warning(f"Failed to clean up workspace for task '{task_id}': {clean_err}")
