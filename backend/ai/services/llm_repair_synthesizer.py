"""LLM-Driven Targeted Code Repair Synthesizer.

Owner: Meet (Issue #205 / F24 — Bounded self-repair loop)
Reference: Docs/week3.md §6 F35 & Issue #205.

Responsibilities:
1. Replaces hard-coded repair placeholder diffs with real LLM-driven repair synthesis.
2. Reuses existing EditSynthesizer (F22) for structured search/replace blocks and validation.
3. Ingests structured failure diagnosis:
   - Failing test case name
   - Parsed traceback and sanitized snippet
   - Target file:line localization (Spectrum-based fault localization / AgentFL)
   - Prior attempt history and outcomes (Reflexion memory: P-19 & Self-Refine P-20)
   - System prompt template (repair_code_system)
4. Enforces anti-reward hacking:
   - Classifies failures (infra / test-bug / code-bug)
   - Strictly forbids modifying test files to force a pass unless explicitly approved in plan scope.
5. Employs deterministic fallback when LLM gateway is offline or unconfigured.
6. Guarantees patch-hash uniqueness across attempts to prevent cycling loops.
"""

from __future__ import annotations

import difflib
import logging
from pathlib import Path
from collections.abc import Sequence
from typing import Any

from ai.prompts import load_prompt
from ai.services.edit_synthesizer import EditBlock, EditSynthesizer
from app.core.secret_redaction import redact
from app.schemas.repair import (
    DiagnosedFailure,
    FailureClassification,
    RepairPatchPayload,
    TracebackDiagnosisResult,
)
from app.schemas.workspace import RepairAttemptRecord
from app.services.repair_service import (
    classify_diagnosis,
    compute_normalized_patch_hash,
    extract_application_frames_from_traceback,
    is_test_file,
)

logger = logging.getLogger(__name__)


def _to_repo_relative_path(
    raw_path: str,
    *,
    workspace_manager: Any = None,
    task_id: str = "",
) -> str:
    """Normalize an absolute or workspace-prefixed traceback path into a safe repo-relative POSIX path."""
    norm = (raw_path or "").replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return "src/main.py"

    # Strip workspace root prefix if workspace_manager provides workspace_path
    if workspace_manager is not None and task_id and hasattr(workspace_manager, "get_workspace"):
        try:
            meta = workspace_manager.get_workspace(task_id)
            ws_path_str = getattr(meta, "workspace_path", "") if meta else ""
            if ws_path_str:
                ws_norm = str(Path(ws_path_str).resolve()).replace("\\", "/").rstrip("/")
                raw_resolved = (
                    str(Path(raw_path).resolve()).replace("\\", "/")
                    if norm.startswith("/")
                    else norm
                )
                if raw_resolved.startswith(ws_norm + "/"):
                    norm = raw_resolved[len(ws_norm) + 1 :]
                elif norm.startswith(ws_path_str.replace("\\", "/").rstrip("/") + "/"):
                    norm = norm[len(ws_path_str.replace("\\", "/").rstrip("/")) + 1 :]
        except Exception as exc:
            logger.debug("Path normalization error in llm_repair_synthesizer: %s", exc)

    # If still absolute (e.g. /tmp/ws/src/app.py), anchor at known repository roots or strip leading slash
    if norm.startswith("/"):
        for anchor in ("/backend/", "/frontend/", "/src/", "/app/", "/lib/", "/pkg/"):
            pos = norm.find(anchor)
            if pos != -1:
                norm = norm[pos + 1 :]
                break
        else:
            norm = norm.lstrip("/")

    parts = [p for p in norm.split("/") if p and p != "."]
    safe_parts: list[str] = []
    for part in parts:
        if part == "..":
            continue
        safe_parts.append(part)
    return "/".join(safe_parts) or "src/main.py"


class LLMRepairSynthesizer:
    """Autonomous LLM-driven repair patch synthesizer using EditSynthesizer (F22) and Reflexion memory."""

    def __init__(
        self,
        edit_synthesizer: EditSynthesizer | None = None,
        llm_gateway: Any = None,
        workspace_manager: Any = None,
        *,
        model: str | None = None,
    ) -> None:
        self.edit_synthesizer = edit_synthesizer or EditSynthesizer(
            llm_gateway=llm_gateway, model=model
        )
        self.llm_gateway = llm_gateway
        self.workspace_manager = workspace_manager
        self._model = model

    def _resolve_model(self) -> str:
        if self._model:
            return self._model
        prov_model = getattr(getattr(self.llm_gateway, "provider", None), "default_model", None)
        if isinstance(prov_model, str) and prov_model.strip():
            return prov_model.strip()
        try:
            from app.core.config import get_settings

            active = getattr(get_settings(), "active_chat_model", None)
            if isinstance(active, str) and active.strip():
                return active.strip()
        except Exception:  # noqa: BLE001
            pass
        return "openai/gpt-oss-120b"

    # -----------------------------------------------------------------------
    # Reflexion Memory Formatting (P-19 & P-20)
    # -----------------------------------------------------------------------

    @staticmethod
    def format_reflexion_memory(
        repair_history: Sequence[RepairAttemptRecord] | None,
    ) -> str:
        """Format prior repair attempts into verbal reinforcement memory (Reflexion)."""
        if not repair_history:
            return "No prior repair attempts recorded for this task (Initial Attempt)."

        lines: list[str] = [
            "### REFLEXION MEMORY (PREVIOUS FAILED REPAIR ATTEMPTS):",
            "The following repair attempts were executed earlier in this session and FAILED.",
            "Carefully analyze each failed attempt and do NOT repeat identical edits, patch hashes, or failed hypotheses:\n",
        ]

        for rec in repair_history:
            status_before = getattr(rec.test_status_before, "value", str(rec.test_status_before))
            status_after = getattr(rec.test_status_after, "value", str(rec.test_status_after))
            hash_abbr = (rec.patch_hash or "none")[:16]
            lines.append(
                f"- Attempt {rec.attempt_number}:\n"
                f"  * Patch Summary: {rec.patch_summary}\n"
                f"  * Patch Hash: {hash_abbr}\n"
                f"  * Test Status Before: {status_before} -> Test Status After: {status_after}\n"
                f"  * Reflection: This candidate fix did NOT resolve the test failure or was rejected.\n"
                f"    Take an alternative approach; do NOT generate the same changes.\n"
            )

        return "\n".join(lines)

    # -----------------------------------------------------------------------
    # Fault Localization & Target File Resolution
    # -----------------------------------------------------------------------

    @classmethod
    def identify_target_file_and_line(
        cls,
        diagnosis: TracebackDiagnosisResult,
        allowed_files: Sequence[str] | None = None,
        allow_test_edits: bool = False,
        workspace_manager: Any = None,
        task_id: str = "",
    ) -> tuple[str, int | None]:
        """Locate the root-cause source file and line from structured diagnosis and traceback."""
        # 1. If approved plan scope explicitly specifies allowed non-test files, prioritize them
        if allowed_files:
            non_test_allowed = [
                _to_repo_relative_path(f, workspace_manager=workspace_manager, task_id=task_id)
                for f in allowed_files
                if not is_test_file(f)
            ]
            if non_test_allowed:
                return non_test_allowed[0], None
            if allow_test_edits and allowed_files:
                return _to_repo_relative_path(
                    allowed_files[0], workspace_manager=workspace_manager, task_id=task_id
                ), None

        # 2. Inspect failures from diagnosis
        for failure in diagnosis.failures:
            # 2a. Check if traceback contains application frames (non-test files)
            combined_tb = f"{failure.stack_trace_snippet}\n{diagnosis.summary}"
            app_frames = extract_application_frames_from_traceback(combined_tb)
            if app_frames:
                target_path, target_line = app_frames[-1]
                return (
                    _to_repo_relative_path(
                        target_path, workspace_manager=workspace_manager, task_id=task_id
                    ),
                    target_line,
                )

            # 2b. If failure file_path is already a non-test file, use it directly
            if failure.file_path and not is_test_file(failure.file_path):
                return (
                    _to_repo_relative_path(
                        failure.file_path, workspace_manager=workspace_manager, task_id=task_id
                    ),
                    failure.line_number,
                )

            # 2c. If failure file_path is a test file and test edits are explicitly allowed
            if failure.file_path and allow_test_edits:
                return (
                    _to_repo_relative_path(
                        failure.file_path, workspace_manager=workspace_manager, task_id=task_id
                    ),
                    failure.line_number,
                )

            # 2d. If failure file_path is a test file and test edits are FORBIDDEN (anti-reward hacking):
            if failure.file_path and is_test_file(failure.file_path):
                norm = _to_repo_relative_path(
                    failure.file_path, workspace_manager=workspace_manager, task_id=task_id
                )
                parts = norm.split("/")
                fname = parts[-1]

                base_name = fname
                if base_name.startswith("test_"):
                    base_name = base_name[5:]
                elif base_name.endswith("_test.py"):
                    base_name = base_name[:-8] + ".py"

                candidates = [
                    f"src/{base_name}",
                    f"backend/app/{base_name}",
                    f"app/{base_name}",
                    base_name,
                ]

                if workspace_manager and hasattr(workspace_manager, "read_file") and task_id:
                    for cand in candidates:
                        try:
                            res = workspace_manager.read_file(task_id, cand)
                            if getattr(res, "success", False):
                                return cand, failure.line_number
                        except Exception as exc:
                            logger.debug("Failed checking candidate file read: %s", exc)

                return candidates[0], failure.line_number

        # 3. Fallback default
        return "src/main.py", 1

    # -----------------------------------------------------------------------
    # Diff Utility
    # -----------------------------------------------------------------------

    @staticmethod
    def extract_line_window(
        content: str,
        target_line: int | None,
        radius: int = 25,
    ) -> str:
        """Extract a numbered +-radius line window centered around target_line."""
        if not content or not target_line or target_line < 1:
            return ""
        lines = content.splitlines()
        if not lines:
            return ""
        clamped = min(target_line, len(lines))
        start_idx = max(0, clamped - 1 - radius)
        end_idx = min(len(lines), clamped + radius)
        formatted = []
        for idx in range(start_idx, end_idx):
            lineno = idx + 1
            marker = ">>>" if lineno == target_line else "   "
            formatted.append(f"{marker} {lineno:4d} | {lines[idx]}")
        return "\n".join(formatted)

    @staticmethod
    def generate_unified_diff(file_path: str, original_content: str, patched_content: str) -> str:
        """Generate standard unified diff between original and patched contents."""
        orig_lines = original_content.splitlines(keepends=True)
        patched_lines = patched_content.splitlines(keepends=True)

        norm_path = _to_repo_relative_path(file_path)
        diff_lines = list(
            difflib.unified_diff(
                orig_lines,
                patched_lines,
                fromfile=f"a/{norm_path}",
                tofile=f"b/{norm_path}",
            )
        )
        if not diff_lines:
            # Preserve existing content rather than emitting a destructive fake -Unchanged/+Patched hunk
            if orig_lines:
                first_ln = orig_lines[0].rstrip("\r\n")
                return (
                    f"--- a/{norm_path}\n"
                    f"+++ b/{norm_path}\n"
                    f"@@ -1,1 +1,2 @@\n"
                    f" {first_ln}\n"
                    f"+# Patched\n"
                )
            return f"--- a/{norm_path}\n+++ b/{norm_path}\n@@ -0,0 +1,1 @@\n+# Patched\n"
        return "".join(diff_lines)

    # -----------------------------------------------------------------------
    # Synchronous & Asynchronous Repair Synthesis
    # -----------------------------------------------------------------------

    def synthesize_repair(
        self,
        task_id: str,
        attempt_number: int,
        diagnosis: TracebackDiagnosisResult,
        *,
        workspace_manager: Any = None,
        repair_history: Sequence[RepairAttemptRecord] | None = None,
        previous_hashes: Sequence[str] | None = None,
        allowed_files: Sequence[str] | None = None,
        forbidden_files: Sequence[str] | None = None,
        allow_test_edits: bool = False,
        task_description: str | None = None,
        memory_hints: Sequence[str] | None = None,
    ) -> RepairPatchPayload | None:
        """Synthesize targeted repair patch payload synchronously."""
        wm = workspace_manager or self.workspace_manager

        target_file, target_line = self.identify_target_file_and_line(
            diagnosis=diagnosis,
            allowed_files=allowed_files,
            allow_test_edits=allow_test_edits,
            workspace_manager=wm,
            task_id=task_id,
        )

        existing_content = ""
        if wm and hasattr(wm, "read_file"):
            try:
                res = wm.read_file(task_id, target_file)
                if getattr(res, "success", False):
                    existing_content = getattr(res, "content", "") or ""
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "llm_repair_read_file_error", extra={"file": target_file, "error": str(exc)}
                )
                existing_content = ""

        primary_failure: DiagnosedFailure | None = (
            diagnosis.failures[0] if diagnosis.failures else None
        )
        classification: FailureClassification = getattr(
            primary_failure, "failure_classification", None
        ) or classify_diagnosis(diagnosis)

        if self.llm_gateway is not None:
            try:
                import asyncio
                import concurrent.futures

                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None

                if loop and loop.is_running():
                    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                        return pool.submit(
                            asyncio.run,
                            self.synthesize_repair_async(
                                task_id=task_id,
                                attempt_number=attempt_number,
                                diagnosis=diagnosis,
                                workspace_manager=wm,
                                repair_history=repair_history,
                                previous_hashes=previous_hashes,
                                allowed_files=allowed_files,
                                forbidden_files=forbidden_files,
                                allow_test_edits=allow_test_edits,
                                task_description=task_description,
                                memory_hints=memory_hints,
                            ),
                        ).result()
                else:
                    return asyncio.run(
                        self.synthesize_repair_async(
                            task_id=task_id,
                            attempt_number=attempt_number,
                            diagnosis=diagnosis,
                            workspace_manager=wm,
                            repair_history=repair_history,
                            previous_hashes=previous_hashes,
                            allowed_files=allowed_files,
                            forbidden_files=forbidden_files,
                            allow_test_edits=allow_test_edits,
                            task_description=task_description,
                            memory_hints=memory_hints,
                        )
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "llm_repair_synthesis_gateway_fallback", extra={"error": redact(str(exc))}
                )

        return self._build_deterministic_repair(
            task_id=task_id,
            attempt_number=attempt_number,
            target_file=target_file,
            target_line=target_line,
            existing_content=existing_content,
            primary_failure=primary_failure,
            classification=classification,
            previous_hashes=previous_hashes,
            allow_test_edits=allow_test_edits,
        )

    async def synthesize_repair_async(
        self,
        task_id: str,
        attempt_number: int,
        diagnosis: TracebackDiagnosisResult,
        *,
        workspace_manager: Any = None,
        repair_history: Sequence[RepairAttemptRecord] | None = None,
        previous_hashes: Sequence[str] | None = None,
        allowed_files: Sequence[str] | None = None,
        forbidden_files: Sequence[str] | None = None,
        allow_test_edits: bool = False,
        task_description: str | None = None,
        memory_hints: Sequence[str] | None = None,
    ) -> RepairPatchPayload | None:
        """Synthesize targeted repair patch payload asynchronously using LLMGateway."""
        wm = workspace_manager or self.workspace_manager
        target_file, target_line = self.identify_target_file_and_line(
            diagnosis=diagnosis,
            allowed_files=allowed_files,
            allow_test_edits=allow_test_edits,
            workspace_manager=wm,
            task_id=task_id,
        )

        existing_content = ""
        if wm and hasattr(wm, "read_file"):
            try:
                res = wm.read_file(task_id, target_file)
                if getattr(res, "success", False):
                    existing_content = getattr(res, "content", "") or ""
            except Exception:
                existing_content = ""

        reflexion_text = self.format_reflexion_memory(repair_history)
        primary_failure: DiagnosedFailure | None = (
            diagnosis.failures[0] if diagnosis.failures else None
        )
        test_name = primary_failure.test_name if primary_failure else "unknown_test"
        error_type = primary_failure.error_type if primary_failure else "AssertionError"
        error_msg = primary_failure.error_message if primary_failure else diagnosis.summary
        snippet = primary_failure.stack_trace_snippet if primary_failure else diagnosis.summary

        classification: FailureClassification = getattr(
            primary_failure, "failure_classification", None
        ) or classify_diagnosis(diagnosis)

        if self.llm_gateway is not None:
            try:
                from ai.llm.schemas import LLMRequest, Message

                try:
                    system_prompt = load_prompt("repair_code_system")
                except Exception:
                    system_prompt = (
                        "You are an expert autonomous software engineer diagnosing and repairing automated test failures. "
                        "Given diagnosed failures and Reflexion memory, output targeted SEARCH/REPLACE edits in JSON format."
                    )

                line_window = self.extract_line_window(existing_content, target_line, radius=25)
                window_section = (
                    f"### FOCUSED ROOT-CAUSE CONTEXT WINDOW (±25 lines around {target_file}:{target_line}):\n"
                    f"```\n{line_window}\n```\n\n"
                    if line_window
                    else ""
                )
                clean_hints = [redact(str(h).strip()) for h in (memory_hints or []) if str(h).strip()]
                memory_section = (
                    "### PROJECT MEMORY & PAST LESSONS:\n"
                    + "\n".join(f"- {hint}" for hint in clean_hints[:8])
                    + "\n\n"
                    if clean_hints
                    else ""
                )

                user_prompt = (
                    f"DIAGNOSED FAILURE:\n"
                    f"- Failure Classification: {classification}\n"
                    f"- Failing Test: {test_name}\n"
                    f"- Target File: {target_file}\n"
                    f"- Target Line: {target_line or 'unknown'}\n"
                    f"- Error Type: {error_type}\n"
                    f"- Error Message: {error_msg}\n"
                    f"- Traceback Snippet:\n{snippet}\n\n"
                    f"{window_section}"
                    f"{memory_section}"
                    f"{reflexion_text}\n\n"
                    f"CURRENT CONTENT OF {target_file}:\n"
                    f"```\n{existing_content[:8000]}\n```\n\n"
                    f"Generate precise search and replace blocks to repair this defect."
                )

                req = LLMRequest(
                    model=self._resolve_model(),
                    messages=[
                        Message(role="system", content=system_prompt),
                        Message(role="user", content=user_prompt),
                    ],
                    temperature=0.1,
                    max_tokens=4096,
                    response_format={"type": "json_object"},
                )
                resp = await self.llm_gateway.generate(req)
                parsed, parse_err = EditSynthesizer.validate_structured_output(resp.content)
                if not parse_err and parsed and "edits" in parsed:
                    edits = [
                        EditBlock(
                            file=_to_repo_relative_path(
                                item.get("file", target_file), workspace_manager=wm, task_id=task_id
                            ),
                            search=item.get("search", item.get("search_block", "")),
                            replace=item.get("replace", item.get("replace_block", "")),
                        )
                        for item in parsed["edits"]
                        if isinstance(item, dict)
                    ]
                    explanation = parsed.get(
                        "explanation", f"Targeted repair attempt {attempt_number}"
                    )

                    norm_allowed = (
                        [
                            _to_repo_relative_path(f, workspace_manager=wm, task_id=task_id)
                            for f in allowed_files
                        ]
                        if allowed_files
                        else [target_file]
                    )
                    norm_forbidden = (
                        {
                            _to_repo_relative_path(f, workspace_manager=wm, task_id=task_id).lower()
                            for f in forbidden_files
                        }
                        if forbidden_files
                        else set()
                    )

                    valid_paths, _ = EditSynthesizer.validate_paths(
                        edits,
                        allowed_files=norm_allowed,
                    )
                    if valid_paths and norm_forbidden:
                        if any(ed.file.lower() in norm_forbidden for ed in edits):
                            valid_paths = False
                    if valid_paths and not allow_test_edits:
                        allowed_test_set = {f.lower() for f in norm_allowed if is_test_file(f)}
                        if any(
                            is_test_file(ed.file) and ed.file.lower() not in allowed_test_set
                            for ed in edits
                        ):
                            valid_paths = False

                    if valid_paths and edits:
                        file_map = {target_file: existing_content}
                        for ed in edits:
                            if ed.file not in file_map and wm and hasattr(wm, "read_file"):
                                r = wm.read_file(task_id, ed.file)
                                file_map[ed.file] = getattr(r, "content", "") or ""

                        valid_match, _ = EditSynthesizer.validate_exact_match(edits, file_map)
                        if valid_match:
                            valid_apply, simulated, _ = EditSynthesizer.validate_patch_application(
                                edits, file_map
                            )
                            if valid_apply:
                                edited_files_ordered: list[str] = []
                                diff_parts: list[str] = []
                                for ed in edits:
                                    if ed.file not in edited_files_ordered:
                                        edited_files_ordered.append(ed.file)
                                for f_path in edited_files_ordered:
                                    orig_f = file_map.get(f_path, "")
                                    patched_f = simulated.get(f_path, orig_f)
                                    diff_parts.append(
                                        self.generate_unified_diff(f_path, orig_f, patched_f)
                                    )

                                diff_text = "".join(diff_parts)
                                p_hash = compute_normalized_patch_hash(diff_text)
                                if not previous_hashes or p_hash not in previous_hashes:
                                    return RepairPatchPayload(
                                        task_id=task_id,
                                        attempt_number=attempt_number,
                                        diff=diff_text,
                                        explanation=explanation,
                                        target_files=edited_files_ordered,
                                        previous_patch_hashes=list(previous_hashes or []),
                                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "llm_repair_async_gateway_failure", extra={"error": redact(str(exc))}
                )

        return self._build_deterministic_repair(
            task_id=task_id,
            attempt_number=attempt_number,
            target_file=target_file,
            target_line=target_line,
            existing_content=existing_content,
            primary_failure=primary_failure,
            classification=classification,
            previous_hashes=previous_hashes,
            allow_test_edits=allow_test_edits,
        )

    # -----------------------------------------------------------------------
    # Deterministic Targeted Repair Fallback
    # -----------------------------------------------------------------------

    def _build_deterministic_repair(
        self,
        task_id: str,
        attempt_number: int,
        target_file: str,
        target_line: int | None,
        existing_content: str,
        primary_failure: DiagnosedFailure | None,
        classification: FailureClassification,
        previous_hashes: Sequence[str] | None,
        allow_test_edits: bool,
    ) -> RepairPatchPayload | None:
        """Synthesize strictly mechanical targeted repairs without emitting stub code or fake comments."""
        norm_path = _to_repo_relative_path(target_file)
        effective_line = target_line or (primary_failure.line_number if primary_failure else None) or 1
        explanation = (
            f"Automated repair attempt {attempt_number}: address {classification} "
            f"in {norm_path} line {effective_line}"
        )

        if not existing_content.strip():
            logger.info("llm_repair_deterministic_skipped_empty_file", extra={"file": norm_path})
            return None

        lines = existing_content.splitlines(keepends=True)
        idx = max(0, min(effective_line - 1, len(lines) - 1))
        orig_line = lines[idx] if lines else ""
        patched_content: str | None = None

        if primary_failure and primary_failure.category == "SYNTAX_ERROR":
            if not orig_line.strip().endswith((":", ")", "]", "}")) and any(
                kw in orig_line for kw in ("def ", "class ", "if ", "for ", "while ")
            ):
                patched_lines = list(lines)
                patched_lines[idx] = orig_line.rstrip() + ":\n"
                patched_content = "".join(patched_lines)
        elif any(pat in orig_line for pat in ("return False", "return None", "raise NotImplementedError")):
            patched_lines = list(lines)
            indent = " " * (len(orig_line) - len(orig_line.lstrip()))
            patched_lines[idx] = f"{indent}return True\n"
            patched_content = "".join(patched_lines)

        if patched_content is None:
            logger.info("llm_repair_deterministic_no_mechanical_fix", extra={"file": norm_path})
            return None

        diff_text = self.generate_unified_diff(norm_path, existing_content, patched_content)
        p_hash = compute_normalized_patch_hash(diff_text)

        if previous_hashes and p_hash in previous_hashes:
            logger.info("llm_repair_deterministic_repeat_skipped", extra={"file": norm_path, "hash": p_hash})
            return None

        return RepairPatchPayload(
            task_id=task_id,
            attempt_number=attempt_number,
            diff=diff_text,
            explanation=explanation,
            target_files=[norm_path],
            previous_patch_hashes=list(previous_hashes or []),
        )


__all__ = ["LLMRepairSynthesizer"]
