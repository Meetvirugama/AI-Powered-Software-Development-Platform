"""Bounded Self-Repair Loop & Failure Healing Orchestrator.

Owner: Meet (Week 3 Day 4: Bounded self-repair loop: collect failures -> targeted patch -> re-test -> max 3 repair attempts)
Reference: Docs/week3.md §6 F35 & §8 Day 4.

Key Responsibilities:
1. Coordinates failure diagnosis with Dev's FailureTracebackAnalyzer.
2. Generates targeted code patches for diagnosed failures (or applies deterministic repair patches).
3. Validates patches with Dev's RepairPatchValidator:
   - Hard task-level budget ceiling of 3 attempts.
   - Rejection of identical repeat patches (anti-cycling).
   - Forbidden file & security constraint guards.
4. Executes test suites via WorkspaceTestRunner and records chronological timeline events.
5. Halts safely when repair budget is exhausted, preventing runaway test loops.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.schemas.repair import (
    DiagnosedFailure,
    FailureCategory,
    PatchValidationResult,
    RepairPatchPayload,
    TestFrameworkName,
    TracebackDiagnosisResult,
)
from app.schemas.workspace import (
    RepairAttemptRecord,
    TestOutcomeStatus,
    WorkspaceExecutionEventType,
    WorkspaceFileWriteRequest,
)

if TYPE_CHECKING:
    from ai.services.edit_synthesizer import EditSynthesizer
    from app.services.repair_service import (
        FailureTracebackAnalyzer,
        RepairPatchValidator,
    )
from sandbox.exceptions import WorkspaceError
from sandbox.test_runner import WorkspaceTestRunner

if TYPE_CHECKING:
    from sandbox.workspace_manager import WorkspaceManager

logger = logging.getLogger(__name__)

MAX_TASK_REPAIR_ATTEMPTS: int = 3


@dataclass
class BoundedRepairOutcome:
    """Telemetry outcome of a bounded self-repair session."""

    task_id: str
    success: bool
    attempts_used: int
    max_attempts: int = MAX_TASK_REPAIR_ATTEMPTS
    budget_exhausted: bool = False
    repair_records: list[RepairAttemptRecord] = field(default_factory=list)
    diagnosed_failures: list[DiagnosedFailure] = field(default_factory=list)
    final_test_status: TestOutcomeStatus = TestOutcomeStatus.FAILED
    final_output_summary: str = ""
    error_message: str | None = None
    duration_ms: float = 0.0


class BoundedRepairLoop:
    """Orchestrates test failure diagnosis, targeted patch validation, and re-testing with a hard 3-attempt ceiling."""

    def __init__(
        self,
        workspace_manager: WorkspaceManager,
        test_runner: WorkspaceTestRunner | None = None,
        traceback_analyzer: FailureTracebackAnalyzer | None = None,
        patch_validator: RepairPatchValidator | None = None,
        repair_synthesizer: LLMRepairSynthesizer | None = None,
        edit_synthesizer: EditSynthesizer | None = None,
        failure_diagnoser: Any = None,
        llm_gateway: Any = None,
        *,
        max_repair_attempts: int = MAX_TASK_REPAIR_ATTEMPTS,
        allow_test_edits: bool = False,
    ) -> None:
        self.workspace_manager = workspace_manager
        self.test_runner = test_runner or WorkspaceTestRunner()
        if traceback_analyzer is None or patch_validator is None:
            from app.services.repair_service import (
                FailureTracebackAnalyzer as DefaultAnalyzer,
            )
            from app.services.repair_service import (
                RepairPatchValidator as DefaultValidator,
            )
            self.traceback_analyzer = traceback_analyzer or DefaultAnalyzer()
            self.patch_validator = patch_validator or DefaultValidator()
        else:
            self.traceback_analyzer = traceback_analyzer
            self.patch_validator = patch_validator

        from ai.services.failure_diagnoser import FailureDiagnoser

        self.failure_diagnoser = failure_diagnoser or FailureDiagnoser()
        self.repair_synthesizer = repair_synthesizer or LLMRepairSynthesizer(
            edit_synthesizer=edit_synthesizer,
            llm_gateway=llm_gateway,
            workspace_manager=workspace_manager,
        )
        self.max_repair_attempts = max_repair_attempts
        self.allow_test_edits = allow_test_edits

    def run_repair_cycle(
        self,
        task_id: str,
        *,
        framework: TestFrameworkName = "pytest",
        test_path: str | None = None,
        patch_synthesizer: Any = None,
        forbidden_files: Sequence[str] | None = None,
        allowed_files: Sequence[str] | None = None,
        allow_test_edits: bool = False,
        plan_scope_files: Sequence[str] | None = None,
        attempt_limit: int | None = None,
        memory_service: Any = None,
        repository_id: Any = None,
    ) -> BoundedRepairOutcome:
        """Run bounded repair loop until tests pass or 3-attempt ceiling is reached."""
        max_attempts = self.max_repair_attempts if attempt_limit is None else min(self.max_repair_attempts, attempt_limit)
        start_time = datetime.now(UTC)
        meta = self.workspace_manager.get_workspace(task_id)
        if not meta:
            raise WorkspaceError(f"Workspace not found for task '{task_id}'. Cannot run repair loop.")

        workspace_path = meta.workspace_path
        if not workspace_path:
            raise WorkspaceError(f"Workspace path not initialized for task '{task_id}'.")

        effective_allow_test_edits = allow_test_edits or self.allow_test_edits
        effective_allowed_files = list(allowed_files or plan_scope_files or []) or None

        # Initial test execution
        initial_run = self._run_tests(
            workspace_path=workspace_path,
            test_path=test_path,
            framework=framework,
            task_id=task_id,
        )

        passed_count = getattr(initial_run, "passed_count", getattr(initial_run, "tests_passed", 0))
        failed_count = getattr(initial_run, "failed_count", getattr(initial_run, "tests_failed", 0))

        if initial_run.status == TestOutcomeStatus.PASSED:
            total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
            return BoundedRepairOutcome(
                task_id=task_id,
                success=True,
                attempts_used=0,
                final_test_status=TestOutcomeStatus.PASSED,
                final_output_summary=f"Tests passed on initial run ({passed_count} passed).",
                duration_ms=total_ms,
            )

        # Diagnose initial failures
        raw_output = f"{initial_run.stdout}\n{initial_run.stderr}"
        diagnosis: TracebackDiagnosisResult = self._diagnose_failures(
            raw_output, framework=framework
        )

        repair_records: list[RepairAttemptRecord] = []
        previous_hashes: list[str] = []
        current_attempts = getattr(meta, "repair_attempts_used", 0)

        memory_hints: list[str] = []
        if memory_service is not None and repository_id is not None and hasattr(memory_service, "get_context_memories"):
            try:
                mem_entries = memory_service.get_context_memories(repository_id, limit=5)
                for entry in mem_entries or []:
                    content = getattr(entry, "content", "") or ""
                    if content:
                        entry_type = getattr(entry, "type", "memory")
                        memory_hints.append(f"[{entry_type}] {content}")
            except Exception as exc:  # noqa: BLE001
                logger.debug("repair_memory_fetch_notice: %s", exc)

        primary_category: FailureCategory | str = (
            diagnosis.failures[0].category if diagnosis.failures else "TEST_FAILURE"
        )
        cat_val = primary_category.value if hasattr(primary_category, "value") else str(primary_category)

        self.workspace_manager.record_timeline_event(
            task_id=task_id,
            event_type=WorkspaceExecutionEventType.TESTS_FAILED,
            message=(
                f"Initial tests failed ({failed_count} failed, status={initial_run.status.value}). "
                f"Diagnosed {len(diagnosis.failures)} failures. Starting bounded repair loop."
            ),
            payload={
                "tests_failed": failed_count,
                "failure_category": cat_val,
                "diagnosed_count": len(diagnosis.failures),
            },
        )

        # Check if failure is an unrecoverable environment error
        is_infra = (
            diagnosis.has_infrastructure_failure
            or not diagnosis.can_attempt_repair
            or getattr(diagnosis, "primary_classification", "") == "infra"
        )
        if is_infra:
            total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
            err_msg = f"Non-repairable infrastructure failure: {diagnosis.summary}"
            return BoundedRepairOutcome(
                task_id=task_id,
                success=False,
                attempts_used=current_attempts,
                budget_exhausted=False,
                diagnosed_failures=diagnosis.failures,
                final_test_status=initial_run.status,
                final_output_summary=raw_output[:500],
                error_message=err_msg,
                duration_ms=total_ms,
            )

        # Bounded repair attempts
        while current_attempts < max_attempts:
            current_attempts += 1
            attempt_start = datetime.now(UTC)

            self.workspace_manager.record_timeline_event(
                task_id=task_id,
                event_type=WorkspaceExecutionEventType.REPAIR_ATTEMPT_STARTED,
                message=f"Starting repair attempt {current_attempts} of {max_attempts}.",
                payload={"attempt_number": current_attempts},
            )

            # 1. Synthesize targeted patch with LLMRepairSynthesizer & Reflexion memory
            patch_payload = self._synthesize_patch(
                task_id=task_id,
                attempt_number=current_attempts,
                diagnosis=diagnosis,
                patch_synthesizer=patch_synthesizer,
                previous_hashes=previous_hashes,
                repair_history=repair_records,
                allowed_files=effective_allowed_files,
                forbidden_files=forbidden_files,
                allow_test_edits=effective_allow_test_edits,
                memory_hints=memory_hints,
            )

            if patch_payload is None:
                logger.info(
                    "repair_no_actionable_patch",
                    extra={"task_id": task_id, "attempt": current_attempts},
                )
                self.workspace_manager.record_timeline_event(
                    task_id=task_id,
                    event_type=WorkspaceExecutionEventType.REPAIR_ATTEMPT_COMPLETED,
                    message=f"No actionable non-stub repair synthesized on attempt {current_attempts}.",
                    payload={"attempt_number": current_attempts},
                )
                repair_records.append(
                    RepairAttemptRecord(
                        task_id=task_id,
                        attempt_number=current_attempts,
                        timestamp=attempt_start.isoformat(),
                        patch_summary="No actionable non-stub repair patch synthesized.",
                        patch_hash=f"no-patch-attempt-{current_attempts}",
                        test_status_before=initial_run.status,
                        test_status_after=TestOutcomeStatus.FAILED,
                        success=False,
                    )
                )
                continue

            # 2. Validate patch with Dev's RepairPatchValidator (with Anti-Reward Hacking Gate)
            validation: PatchValidationResult = self.patch_validator.validate_patch(
                patch_payload,
                allowed_files=effective_allowed_files,
                forbidden_files=list(forbidden_files) if forbidden_files else None,
                max_attempts=max_attempts,
                allow_test_edits=effective_allow_test_edits,
            )

            if not validation.is_valid:
                reasons = (
                    list(validation.violations)
                    if getattr(validation, "violations", None)
                    else list(getattr(validation, "rejection_reasons", None) or [])
                )
                if not reasons and getattr(validation, "rejection_reason", None):
                    reasons = [str(validation.rejection_reason)]
                err_summary = "; ".join(reasons) or "Patch validation failed."
                logger.warning(
                    "repair_patch_rejected",
                    extra={"task_id": task_id, "attempt": current_attempts, "reasons": reasons},
                )
                self.workspace_manager.record_timeline_event(
                    task_id=task_id,
                    event_type=WorkspaceExecutionEventType.EXECUTION_FAILED,
                    message=f"Repair patch rejected on attempt {current_attempts}: {err_summary}",
                    payload={"reasons": reasons},
                )
                repair_records.append(
                    RepairAttemptRecord(
                        task_id=task_id,
                        attempt_number=current_attempts,
                        timestamp=attempt_start.isoformat(),
                        patch_summary=f"Rejected: {err_summary}",
                        patch_hash=validation.patch_hash,
                        test_status_before=initial_run.status,
                        test_status_after=TestOutcomeStatus.FAILED,
                        success=False,
                    )
                )
                continue

            # Record patch hash to prevent identical repeats
            if validation.patch_hash:
                previous_hashes.append(validation.patch_hash)

            # 3. Apply patch in workspace
            self._apply_patch_files(task_id, patch_payload)

            # Update workspace repair attempt metadata if supported
            if hasattr(self.workspace_manager, "increment_repair_attempts"):
                self.workspace_manager.increment_repair_attempts(task_id)

            # 4. Re-run tests
            retest_run = self._run_tests(
                workspace_path=workspace_path,
                test_path=test_path,
                framework=framework,
                task_id=task_id,
            )

            retest_output = f"{retest_run.stdout}\n{retest_run.stderr}"
            is_success = retest_run.status == TestOutcomeStatus.PASSED
            retest_passed = getattr(retest_run, "passed_count", getattr(retest_run, "tests_passed", 0))
            retest_failed = getattr(retest_run, "failed_count", getattr(retest_run, "tests_failed", 0))

            record = RepairAttemptRecord(
                task_id=task_id,
                attempt_number=current_attempts,
                timestamp=attempt_start.isoformat(),
                patch_summary=patch_payload.explanation,
                patch_hash=validation.patch_hash,
                test_status_before=initial_run.status,
                test_status_after=retest_run.status,
                success=is_success,
            )
            repair_records.append(record)

            self.workspace_manager.record_timeline_event(
                task_id=task_id,
                event_type=WorkspaceExecutionEventType.REPAIR_ATTEMPT_COMPLETED,
                message=(
                    f"Repair attempt {current_attempts} completed with status {retest_run.status.value} "
                    f"({retest_passed} passed, {retest_failed} failed)."
                ),
                payload={
                    "attempt_number": current_attempts,
                    "status": retest_run.status.value,
                    "passed": retest_passed,
                    "failed": retest_failed,
                    "success": is_success,
                },
            )

            if is_success:
                total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
                return BoundedRepairOutcome(
                    task_id=task_id,
                    success=True,
                    attempts_used=current_attempts,
                    budget_exhausted=False,
                    repair_records=repair_records,
                    diagnosed_failures=diagnosis.failures,
                    final_test_status=TestOutcomeStatus.PASSED,
                    final_output_summary=f"Repaired successfully on attempt {current_attempts}.",
                    duration_ms=total_ms,
                )

            # Re-diagnose for next attempt
            diagnosis = self._diagnose_failures(retest_output, framework=framework)

        # Budget exhausted
        total_ms = (datetime.now(UTC) - start_time).total_seconds() * 1000
        msg = f"Bounded self-repair exhausted maximum budget of {max_attempts} attempts without passing all tests."
        logger.warning("repair_budget_exhausted", extra={"task_id": task_id, "attempts": current_attempts})

        self.workspace_manager.record_timeline_event(
            task_id=task_id,
            event_type=WorkspaceExecutionEventType.REPAIR_BUDGET_EXHAUSTED,
            message=msg,
            payload={"attempts_used": current_attempts, "max_attempts": max_attempts},
        )

        return BoundedRepairOutcome(
            task_id=task_id,
            success=False,
            attempts_used=current_attempts,
            budget_exhausted=True,
            repair_records=repair_records,
            diagnosed_failures=diagnosis.failures,
            final_test_status=TestOutcomeStatus.FAILED,
            final_output_summary=msg,
            error_message=msg,
            duration_ms=total_ms,
        )

    def _synthesize_patch(
        self,
        task_id: str,
        attempt_number: int,
        diagnosis: TracebackDiagnosisResult,
        patch_synthesizer: Any = None,
        previous_hashes: Sequence[str] | None = None,
        repair_history: Sequence[RepairAttemptRecord] | None = None,
        allowed_files: Sequence[str] | None = None,
        forbidden_files: Sequence[str] | None = None,
        allow_test_edits: bool = False,
        memory_hints: Sequence[str] | None = None,
    ) -> RepairPatchPayload | None:
        """Synthesize a repair patch payload using LLMRepairSynthesizer or custom callback."""
        if callable(patch_synthesizer):
            res = patch_synthesizer(task_id, attempt_number, diagnosis)
            if isinstance(res, RepairPatchPayload):
                if previous_hashes and not res.previous_patch_hashes:
                    res.previous_patch_hashes = list(previous_hashes)
                return res

        # Autonomous LLM / EditSynthesizer driven repair synthesis (Issue #205 / F24)
        return self.repair_synthesizer.synthesize_repair(
            task_id=task_id,
            attempt_number=attempt_number,
            diagnosis=diagnosis,
            workspace_manager=self.workspace_manager,
            repair_history=repair_history,
            previous_hashes=previous_hashes,
            allowed_files=allowed_files,
            forbidden_files=forbidden_files,
            allow_test_edits=allow_test_edits or self.allow_test_edits,
            memory_hints=memory_hints,
        )

    @staticmethod
    def _slice_diff_for_file(diff_text: str, target_file: str) -> str:
        """Extract only the unified diff section corresponding to target_file when multi-file diffs exist."""
        if not diff_text.strip() or not target_file:
            return diff_text

        norm_target = target_file.replace("\\", "/").strip().lstrip("./")
        sections = re.split(r"(?m)(?=^---\s+)", diff_text)
        matched_sections: list[str] = []
        for sec in sections:
            if not sec.strip():
                continue
            header_match = re.search(
                r"^\+\+\+\s+(?:b/)?([^\s\t\r\n]+)",
                sec,
                re.MULTILINE,
            )
            if header_match:
                header_path = header_match.group(1).replace("\\", "/").strip().lstrip("./")
                if header_path == norm_target or header_path.endswith(f"/{norm_target}"):
                    matched_sections.append(sec)

        if matched_sections:
            return "\n".join(matched_sections)
        return diff_text

    @staticmethod
    def _extract_patched_content(existing_content: str, diff_text: str, target_file: str, explanation: str) -> str:
        """Apply unified diff hunks or reconstructed content to existing file content safely."""
        scoped_diff = BoundedRepairLoop._slice_diff_for_file(diff_text, target_file)
        if not scoped_diff.strip():
            return existing_content or f"# Repaired content for {target_file}\n# Patch: {explanation}\n"

        # 1. Hunk-based replacement for standard multi-line unified diffs
        hunks = re.split(r"(?m)^@@\s+-[0-9,]+\s+\+[0-9,]+\s+@@.*$", scoped_diff)
        if len(hunks) > 1 and existing_content:
            content = existing_content
            applied_any = False
            for hunk in hunks[1:]:
                lines = hunk.splitlines()
                old_chunk_lines: list[str] = []
                new_chunk_lines: list[str] = []
                removed: list[str] = []
                added: list[str] = []
                for line in lines:
                    if line.startswith(("---", "+++")):
                        continue
                    if line.startswith("-"):
                        removed.append(line[1:])
                        old_chunk_lines.append(line[1:])
                    elif line.startswith("+"):
                        added.append(line[1:])
                        new_chunk_lines.append(line[1:])
                    elif line.startswith(" "):
                        old_chunk_lines.append(line[1:])
                        new_chunk_lines.append(line[1:])
                if old_chunk_lines and "\n".join(old_chunk_lines) in content:
                    content = content.replace("\n".join(old_chunk_lines), "\n".join(new_chunk_lines), 1)
                    applied_any = True
                elif removed:
                    rem_block = "\n".join(removed)
                    add_block = "\n".join(added)
                    if rem_block in content:
                        content = content.replace(rem_block, add_block, 1)
                        applied_any = True
            if applied_any:
                return content

        # 2. Sequential removed vs added line application
        removed_lines: list[str] = []
        added_lines: list[str] = []
        for raw_line in scoped_diff.splitlines():
            if raw_line.startswith(("---", "+++", "@@")):
                continue
            if raw_line.startswith("-"):
                removed_lines.append(raw_line[1:])
            elif raw_line.startswith("+"):
                added_lines.append(raw_line[1:])

        if existing_content and removed_lines:
            removed_block = "\n".join(removed_lines)
            added_block = "\n".join(added_lines)
            if removed_block in existing_content:
                return existing_content.replace(removed_block, added_block, 1)
            stripped_rem = removed_block.strip()
            if stripped_rem and stripped_rem in existing_content:
                return existing_content.replace(stripped_rem, added_block.strip(), 1)
            reconstructed_check = [
                raw_line[1:]
                for raw_line in scoped_diff.splitlines()
                if not raw_line.startswith(("---", "+++", "@@", "-")) and raw_line.startswith(("+", " "))
            ]
            if len(reconstructed_check) >= max(1, len(existing_content.splitlines()) // 2):
                return "\n".join(reconstructed_check) + "\n"
            return existing_content

        if existing_content and added_lines and not removed_lines:
            return existing_content.rstrip("\n") + "\n" + "\n".join(added_lines) + "\n"

        if added_lines:
            reconstructed: list[str] = []
            for raw_line in scoped_diff.splitlines():
                if raw_line.startswith(("---", "+++", "@@", "-")):
                    continue
                if raw_line.startswith(("+", " ")):
                    reconstructed.append(raw_line[1:])
            if reconstructed:
                return "\n".join(reconstructed) + "\n"

        if existing_content:
            return existing_content
        return f"# Repaired content for {target_file}\n# Patch: {explanation}\n"

    def _apply_patch_files(self, task_id: str, patch_payload: RepairPatchPayload) -> None:
        """Apply patch to workspace target files safely."""
        meta = self.workspace_manager.get_workspace(task_id)
        if not meta or not meta.workspace_path:
            raise WorkspaceError(f"Cannot apply patch: workspace missing for '{task_id}'")

        target_files = list(patch_payload.target_files or [])
        if not target_files:
            # Extract from diff header if target_files was omitted
            for match in re.finditer(r"^\+\+\+\s+(?:b/)?([^\s\t\r\n]+)", patch_payload.diff, re.MULTILINE):
                path = match.group(1).strip()
                if path and path != "/dev/null" and path not in target_files:
                    target_files.append(path)

        for target_file in target_files:
            existing_content = ""
            if hasattr(self.workspace_manager, "read_file"):
                try:
                    read_res = self.workspace_manager.read_file(task_id=task_id, file_path=target_file)
                    if getattr(read_res, "success", False):
                        existing_content = getattr(read_res, "content", "") or ""
                except Exception as exc:  # noqa: BLE001
                    logger.debug("workspace_read_for_patch_error", extra={"error": str(exc), "file": target_file})
                    existing_content = ""

            content = self._extract_patched_content(
                existing_content=existing_content,
                diff_text=patch_payload.diff,
                target_file=target_file,
                explanation=patch_payload.explanation,
            )

            if hasattr(self.workspace_manager, "write_file"):
                self.workspace_manager.write_file(
                    task_id=task_id,
                    file_path=target_file,
                    content=content,
                    create_parents=True,
                )
            elif hasattr(self.workspace_manager, "safe_write_file"):
                req = WorkspaceFileWriteRequest(
                    task_id=task_id,
                    file_path=target_file,
                    content=content,
                    create_directories=True,
                )
                self.workspace_manager.safe_write_file(req)

    def _run_tests(
        self,
        *,
        workspace_path: str,
        test_path: str | None,
        framework: str,
        task_id: str,
    ) -> Any:
        """Safely execute tests with test_runner, adapting across WorkspaceTestRunner and mock signatures."""
        try:
            return self.test_runner.run_tests(
                workspace_path=workspace_path,
                test_path=test_path,
                framework="pytest" if framework == "pytest" else "jest",
            )
        except TypeError:
            from pathlib import Path

            from app.schemas.workspace import WorkspaceTestExecutionRequest

            req = WorkspaceTestExecutionRequest(
                task_id=task_id,
                framework=framework,
                test_path=test_path,
            )
            return self.test_runner.run_tests(
                workspace_root=Path(workspace_path),
                request=req,
            )

    def _diagnose_failures(self, raw_output: str, framework: str) -> TracebackDiagnosisResult:
        """Safely invoke traceback analyzer and enrich failures with FailureDiagnoser."""
        if hasattr(self.traceback_analyzer, "diagnose"):
            result = self.traceback_analyzer.diagnose(raw_output, framework=framework)
        else:
            result = self.traceback_analyzer.analyze_traceback(raw_output, framework=framework)

        try:
            structured_diags = self.failure_diagnoser.diagnose_failure(raw_output, framework=framework)
        except Exception as exc:  # noqa: BLE001
            logger.debug("failure_diagnoser_notice: %s", exc)
            return result

        if structured_diags and result.failures:
            for idx, failure in enumerate(result.failures):
                diag = structured_diags[min(idx, len(structured_diags) - 1)]
                if not getattr(failure, "suggested_action", None) and getattr(diag, "suggested_action", None):
                    failure.suggested_action = diag.suggested_action
                if diag.root_cause_file and (
                    not failure.file_path or self.failure_diagnoser.is_test_file(failure.file_path)
                ) and not self.failure_diagnoser.is_test_file(diag.root_cause_file):
                    failure.file_path = diag.root_cause_file
                    failure.line_number = diag.root_cause_line
                if not getattr(failure, "stack_trace_snippet", None) and getattr(diag, "raw_snippet", None):
                    failure.stack_trace_snippet = diag.raw_snippet
        elif structured_diags and not result.failures:
            from app.services.repair_service import classify_diagnosis

            for diag_idx, diag in enumerate(structured_diags, start=1):
                app_frame = next((fr for fr in diag.frames if not getattr(fr, "is_test_frame", False)), None)
                result.failures.append(
                    DiagnosedFailure(
                        failure_id=f"diag-{diag_idx}",
                        category="TEST_FAILURE",
                        test_name=diag.failed_test_name,
                        file_path=diag.root_cause_file or (app_frame.file_path if app_frame else None),
                        line_number=diag.root_cause_line or (app_frame.line_number if app_frame else None),
                        error_type=diag.error_type or "Error",
                        error_message=diag.error_message or "",
                        is_repairable=not bool(result.has_infrastructure_failure),
                        stack_trace_snippet=diag.raw_snippet or "",
                        suggested_action=diag.suggested_action,
                    )
                )
            result.total_failed = max(result.total_failed, len(result.failures))
            result.can_attempt_repair = not bool(result.has_infrastructure_failure)
            if not result.has_infrastructure_failure:
                result.primary_classification = classify_diagnosis(result)
                result.summary = (
                    f"Diagnosed {len(result.failures)} failure(s) via FailureDiagnoser: "
                    f"{result.failures[0].error_type}: {result.failures[0].error_message}"
                )
        return result


from ai.services.llm_repair_synthesizer import LLMRepairSynthesizer

__all__ = [
    "MAX_TASK_REPAIR_ATTEMPTS",
    "BoundedRepairLoop",
    "BoundedRepairOutcome",
    "LLMRepairSynthesizer",
]
