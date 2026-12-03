"""Adaptive Plan Replanner — Bounded Failure Recovery and Graph Rerouting.

Owner: Meet & Dev (task.md §3, §5 A, §6 Item 7).
Re-plans remaining steps from the last verified checkpoint when a step fails,
instead of restarting the entire plan or repeating previously verified actions.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from app.core.input_security import UnsafePathError, validate_repo_relative_path
from app.core.secret_redaction import redact
from app.models.task import AgentTask
from app.schemas.plan import (
    PlanDependencyGraph,
    PlanStep,
    StructuredPlan,
)
from ai.security.provenance import TrustLevel
from ai.security.taint_tracker import get_taint_tracker

from ai.context.task_context import TaskContextManifest

if TYPE_CHECKING:
    from ai.llm.client import LLMGateway

logger = logging.getLogger(__name__)


class PlanReplanner:
    """Computes targeted recovery plans from verified execution checkpoints."""

    def __init__(self, llm_gateway: LLMGateway | None = None) -> None:
        self._gateway = llm_gateway

    @staticmethod
    def _approved_scope_set(original_plan: StructuredPlan) -> set[str]:
        """Collect normalized repo-relative paths authorized in original_plan."""
        allowed: set[str] = set()
        for raw in (
            *(original_plan.expected_files or []),
            *(original_plan.expected_files_to_modify or []),
            *(original_plan.relevant_files or []),
        ):
            cleaned = str(raw).replace("\\", "/").lstrip("./")
            if cleaned:
                allowed.add(cleaned)
        for st in original_plan.steps or []:
            for raw in getattr(st, "expected_files", []) or []:
                cleaned = str(raw).replace("\\", "/").lstrip("./")
                if cleaned:
                    allowed.add(cleaned)
        return allowed

    @classmethod
    def detect_scope_expansion(
        cls,
        original_plan: StructuredPlan,
        candidate: StructuredPlan | Sequence[str],
    ) -> list[str]:
        """Return any file paths in candidate outside original_plan's approved scope."""
        allowed = cls._approved_scope_set(original_plan)
        if not allowed:
            return []

        candidate_files: list[str] = []
        if isinstance(candidate, StructuredPlan):
            for st in candidate.steps or []:
                for raw in getattr(st, "expected_files", []) or []:
                    candidate_files.append(str(raw))
        else:
            candidate_files = [str(f) for f in (candidate or [])]

        expanded: list[str] = []
        seen: set[str] = set()
        for raw in candidate_files:
            cleaned = raw.replace("\\", "/").lstrip("./")
            if cleaned and cleaned not in allowed and cleaned not in seen:
                seen.add(cleaned)
                expanded.append(cleaned)
        return expanded

    def _synthesize_recovery_guidance(
        self,
        task: AgentTask,
        failed_step: PlanStep | None,
        failed_step_id: str,
        failure_reason: str,
        completed_step_ids: Sequence[str],
        context: TaskContextManifest,
    ) -> dict[str, Any] | None:
        """Use optional LLMGateway to propose targeted recovery step metadata."""
        if self._gateway is None or not hasattr(self._gateway, "generate"):
            return None

        try:
            from ai.llm.schemas import LLMRequest, Message
            from app.core.config import get_settings

            prompt = (
                "Produce a concise JSON recovery step for a failed autonomous software engineering step.\n"
                f"Task: {redact(getattr(task, 'title', '') or '')}\n"
                f"Failed step ID: {failed_step_id}\n"
                f"Failed step description: {redact(getattr(failed_step, 'description', '') or '')}\n"
                f"Failure reason: {redact(failure_reason[:500])}\n"
                f"Completed steps preserved: {list(completed_step_ids)}\n"
                f"Original expected files: {list(getattr(failed_step, 'expected_files', []) or context.target_files or [])}\n\n"
                "Return JSON with keys: title (string), description (string), "
                "expected_files (list of repo-relative paths), verification (list of strings)."
            )
            from app.core.config import get_settings

            req = LLMRequest(
                model=get_settings().active_chat_model,
                messages=[
                    Message(role="system", content="You output strict JSON objects for software recovery planning."),
                    Message(role="user", content=prompt),
                ],
                temperature=0.1,
                max_tokens=1024,
                response_format={"type": "json_object"},
            )

            async def _call():
                return await self._gateway.generate(req)

            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None

            if loop and loop.is_running():
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    resp = pool.submit(asyncio.run, _call()).result()
            else:
                resp = asyncio.run(_call())

            raw_content = getattr(resp, "content", "") or ""
            parsed = json.loads(raw_content)
            if not isinstance(parsed, dict):
                return None

            safe_files: list[str] = []
            for f in parsed.get("expected_files") or []:
                try:
                    safe_files.append(validate_repo_relative_path(str(f)))
                except UnsafePathError:
                    continue
            parsed["expected_files"] = safe_files
            return parsed
        except Exception as exc:  # noqa: BLE001
            logger.debug("PlanReplanner LLM synthesis fallback: %s", redact(str(exc)))
            return None

    def replan_from_failure(
        self,
        task: AgentTask,
        original_plan: StructuredPlan,
        failed_step_id: str,
        failure_reason: str,
        completed_step_ids: Sequence[str],
        context: TaskContextManifest,
        max_recovery_attempts: int = 2,
    ) -> StructuredPlan:
        """Construct a revised plan retaining verified steps and splicing targeted repair steps."""
        step_map = {s.step_id: s for s in original_plan.steps}
        failed_step = step_map.get(failed_step_id)

        # Check if the failed step defined an explicit recovery transition
        custom_recovery_id = None
        if failed_step:
            for tr in getattr(failed_step, "transitions", []) or []:
                if tr.outcome in ("failure", "blocked", "timeout") and tr.recovery_step_id:
                    custom_recovery_id = tr.recovery_step_id
                    break

        new_steps: list[PlanStep] = []

        # 1. Retain already completed steps
        for sid in completed_step_ids:
            if sid in step_map:
                new_steps.append(step_map[sid])

        # 2. Insert targeted recovery step for the failed action (optionally LLM-assisted)
        recovery_step_id = custom_recovery_id or f"recovery_{failed_step_id}"
        failed_desc = getattr(failed_step, "description", "") if failed_step else "execution step"
        failed_files = getattr(failed_step, "expected_files", []) if failed_step else context.target_files
        llm_guidance = self._synthesize_recovery_guidance(
            task=task,
            failed_step=failed_step,
            failed_step_id=failed_step_id,
            failure_reason=failure_reason,
            completed_step_ids=completed_step_ids,
            context=context,
        )
        rec_title = (
            redact(str(llm_guidance["title"]))[:250]
            if llm_guidance and isinstance(llm_guidance.get("title"), str) and llm_guidance["title"].strip()
            else f"Repair and recover: {getattr(failed_step, 'title', failed_step_id)}"
        )
        rec_desc = (
            redact(str(llm_guidance["description"]))
            if llm_guidance and isinstance(llm_guidance.get("description"), str) and llm_guidance["description"].strip()
            else (
                f"Diagnose and resolve failure in '{failed_step_id}' ({redact(failure_reason[:150])}). "
                f"Re-apply fix for: {failed_desc}"
            )
        )
        rec_files = (
            list(llm_guidance["expected_files"])
            if llm_guidance and llm_guidance.get("expected_files")
            else list(failed_files)
        )
        rec_verification = (
            [redact(str(v)) for v in llm_guidance["verification"]]
            if llm_guidance and isinstance(llm_guidance.get("verification"), list) and llm_guidance["verification"]
            else [f"Resolution of failure verified: {redact(failure_reason[:80])}"]
        )

        # Derive parent provenance lineage from failed step
        parent_prov_ids: list[str] = []
        if failed_step:
            if getattr(failed_step, "provenance", None):
                parent_prov_ids.append(failed_step.provenance.provenance_id)
            parent_prov_ids.extend(getattr(failed_step, "provenance_ids", []) or [])

        tracker = get_taint_tracker()
        rec_prov = tracker.propagate(
            parent_ids=parent_prov_ids,
            transformation="replan_recovery",
            trust_level=TrustLevel.MODEL_GENERATED,
            source_type="plan_step",
            metadata={"recovery_for_step": failed_step_id, "failure_reason": redact(failure_reason[:100])},
        )

        recovery_step = PlanStep(
            step_id=recovery_step_id,
            title=rec_title,
            description=rec_desc,
            action_type="modify",
            expected_files=rec_files,
            target_symbols=getattr(failed_step, "target_symbols", []) if failed_step else [],
            depends_on=[sid for sid in completed_step_ids if sid != failed_step_id],
            tests_to_run=getattr(failed_step, "tests_to_run", []) or [context.test_command],
            verification=rec_verification,
            provenance=rec_prov,
            provenance_ids=[rec_prov.provenance_id] + parent_prov_ids,
            taint_status=rec_prov.is_tainted(),
        )
        new_steps.append(recovery_step)

        # 3. Append remaining steps from original plan, updating their dependencies
        for step in original_plan.steps:
            if step.step_id not in completed_step_ids and step.step_id != failed_step_id:
                # Update dependencies so that if it depended on failed_step_id, it now depends on recovery_step_id
                updated_deps = [
                    recovery_step_id if dep == failed_step_id else dep
                    for dep in (step.dependencies or step.depends_on)
                ]
                updated_step = step.model_copy(
                    update={
                        "depends_on": updated_deps,
                        "dependencies": updated_deps,
                    }
                )
                new_steps.append(updated_step)

        # Validate new DAG
        graph = PlanDependencyGraph(new_steps)
        graph.validate()

        # Build revised plan
        revised_plan = original_plan.model_copy(
            update={
                "plan_version": (original_plan.plan_version or 1) + 1,
                "summary": f"{original_plan.summary} (Recovered from {failed_step_id} failure)",
                "steps": new_steps,
            }
        )
        return revised_plan

    def replan_from_checkpoint(
        self,
        original_plan: StructuredPlan,
        failed_step_id: str | None = None,
        failure_reason: str = "Execution error",
        last_verified_checkpoint: Any = None,
        additional_requirements: Sequence[Any] | None = None,
    ) -> StructuredPlan:
        """Convenience method to replan directly using an ExecutionCheckpoint."""
        completed_step_ids = []
        if last_verified_checkpoint:
            completed_step_ids = list(getattr(last_verified_checkpoint, "completed_step_ids", []) or [])

        step_id_to_recover = failed_step_id
        if not step_id_to_recover:
            for s in original_plan.steps:
                if s.step_id not in completed_step_ids:
                    step_id_to_recover = s.step_id
                    break
        if not step_id_to_recover:
            step_id_to_recover = original_plan.steps[0].step_id if original_plan.steps else "step-recovery"

        context = TaskContextManifest(
            snapshot_id="replan_snapshot",
            commit_sha=getattr(last_verified_checkpoint, "workspace_revision", "head"),
            target_files=list(original_plan.expected_files_to_modify or []),
        )
        dummy_task = AgentTask(
            title=original_plan.summary or "Recovery Task",
            description=original_plan.problem_statement or "Re-planning from failure",
        )
        return self.replan_from_failure(
            task=dummy_task,
            original_plan=original_plan,
            failed_step_id=step_id_to_recover,
            failure_reason=failure_reason,
            completed_step_ids=completed_step_ids,
            context=context,
        )

