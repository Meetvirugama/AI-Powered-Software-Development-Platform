"""Static-first synchronous Quick Scan pipeline (Phase 1 / §15 / B1)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import logging
import time
from typing import Any
from uuid import UUID, uuid4

from fastapi import Request
from pydantic import ValidationError
from sqlalchemy.orm import Session

from ai.llm.schemas import (
    LLMError,
    LLMPayloadTooLargeError,
    LLMRateLimitError,
    LLMTimeoutError,
    LLMUnavailableError,
    LLMValidationError,
)
from app.api.v1.analysis.common import (
    _get_service,
    _invoke_service_method,
    _owned_repository_async,
    _request_user_id,
    assign_persistent_finding_ids,
)
from app.api.v1.dependencies import ensure_min_role
from app.core.database import run_db
from app.core.errors import APIError, ErrorCode
from app.core.secret_redaction import redact, redact_obj
from app.core.stage_metrics import StageExecutionTimer
from app.models.user import UserRole
from app.schemas.analysis import (
    AnalyzerRunStatusSchema,
    BugDetectionRequest,
    BugDetectionResponse,
    BugFinding,
)
from app.services.bug_detection_orchestrator import (
    filter_and_rank_findings,
    merge_and_deduplicate_findings,
    normalize_and_ground_findings,
    resolve_bug_target_and_build_context_async,
)
from app.services.bug_graph_context_service import BugGraphContextService
from app.services.bug_validation_service import BugValidationService
from app.services.explanation_orchestrator import record_analysis_run
from app.services.investigation.models import AnalyzerRunStatus, compute_completeness
from app.services.investigation.stages.static_analysis import StaticCandidateService
from app.services.investigation.stages.verification import VerificationEngine

logger = logging.getLogger(__name__)


def _classify_ai_outage(exc: Exception) -> tuple[bool, str, str]:
    """Return `(is_expected_outage, analyzer_status, reason)` for graceful AI degradation."""
    root = getattr(exc, "__cause__", None) or exc
    if isinstance(root, (LLMTimeoutError, TimeoutError)):
        return True, "TIMED_OUT", "timeout"
    if isinstance(root, LLMRateLimitError) or getattr(exc, "status_code", None) == 429:
        return True, "FAILED", "rate_limited"
    if isinstance(root, LLMPayloadTooLargeError) or getattr(exc, "status_code", None) == 413:
        return True, "SKIPPED", "payload_too_large"
    if isinstance(root, LLMValidationError):
        return False, "FAILED", f"invalid_llm_output: {redact(str(root))[:150]}"
    if isinstance(root, (LLMUnavailableError, LLMError)):
        return True, "FAILED", redact(str(root))[:180] or type(root).__name__
    if isinstance(exc, APIError) and exc.status_code in (413, 429, 502, 503, 504):
        return True, "FAILED", redact(exc.message)[:180] or f"http_{exc.status_code}"
    return False, "FAILED", redact(str(exc))[:180] or type(exc).__name__


class QuickScanPipeline:
    """Synchronous static-first bug scan that degrades gracefully on AI provider outages."""

    def __init__(
        self,
        *,
        static_service: StaticCandidateService | None = None,
        verification_engine: VerificationEngine | None = None,
        validation_service: BugValidationService | None = None,
    ) -> None:
        self.static_service = static_service or StaticCandidateService()
        self.verification_engine = verification_engine or VerificationEngine()
        self.validation_service = validation_service or BugValidationService()

    async def run(
        self,
        *,
        repository_id: UUID,
        payload: BugDetectionRequest,
        request: Request,
        db: Session,
        service: Any | None = None,
        on_stage: Callable[[str, str], Awaitable[None]] | None = None,
        record_run_fn: Callable[..., Any] = record_analysis_run,
    ) -> BugDetectionResponse:
        async def _stage(name: str, message: str) -> None:
            if on_stage is not None:
                await on_stage(name, message)

        ensure_min_role(request, UserRole.DEVELOPER)
        timer = StageExecutionTimer("detect_bugs", context_budget=payload.options.max_context_tokens)
        user_id = _request_user_id(request)
        repo = await _owned_repository_async(repository_id, request, db)

        await _stage("retrieving_context", "Resolving target and building bug detection context...")
        with timer.measure("target_resolution_and_context"):
            resolved = await resolve_bug_target_and_build_context_async(
                repository_id,
                repo,
                payload,
                db,
                user_id=user_id,
                github_source_service=getattr(request.app.state, "github_source_service", None),
            )
            payload.target = resolved.target

        run_id = str(uuid4())
        is_real_db = hasattr(db, "query") and getattr(db, "_is_mock_db", None) is not True
        if is_real_db and not (resolved.code_content or "").strip():
            missing_ctx = list(
                dict.fromkeys(
                    [
                        *(resolved.missing_context or []),
                        *(
                            [resolved.source_error_message]
                            if getattr(resolved, "source_error_message", None)
                            else []
                        ),
                    ]
                )
            )
            if not missing_ctx:
                missing_ctx = [
                    f"Source code unavailable for '{resolved.target.path}' from indexed chunks and GitHub fallback."
                ]
            timer.record_tokens(prompt_tokens=0, completion_tokens=0, context_utilized=0)
            stage_metrics = timer.finish().to_dict()
            insufficient_response = BugDetectionResponse(
                run_id=run_id,
                repository_id=str(repository_id),
                status="INSUFFICIENT_CONTEXT",
                target=resolved.target,
                revision=resolved.revision,
                findings=[],
                total_findings=0,
                static_findings_count=0,
                ai_findings_count=0,
                missing_context=missing_ctx,
                source_analyzed=False,
                source_provenance=getattr(resolved, "source_provenance", None) or "none",
                analyzers_run=[],
                analyzer_statuses=[],
                completeness=0.0,
                scanner_notes=[],
                stage_metrics=stage_metrics,
            )
            insufficient_response = BugDetectionResponse.model_validate(
                redact_obj(insufficient_response.model_dump(mode="json"))
            )
            if payload.options.persist_run:
                await run_db(
                    db,
                    record_run_fn,
                    request.app.state,
                    db,
                    run_id=insufficient_response.run_id,
                    repository_id=repository_id,
                    user_id=user_id,
                    feature_type="detect_bugs",
                    status="INSUFFICIENT_CONTEXT",
                    target=insufficient_response.target,
                    revision=insufficient_response.revision,
                    result_payload=insufficient_response.model_dump(mode="json"),
                    findings=[],
                    findings_count=0,
                    error_message="; ".join(missing_ctx),
                    prompt_id="bug_detection_system",
                )
            return insufficient_response

        analyzers_run: list[str] = []
        analyzer_statuses: list[AnalyzerRunStatus] = []
        parser_warnings: list[str] = []
        scanner_notes: list[str] = []
        static_grounded: list[BugFinding] = []
        full_text = getattr(resolved, "_full_text_unredacted", None)

        # 1. Deterministic Static-First Analysis (full unredacted file -> filter to target scope)
        if payload.include_static:
            await _stage("running_static_rules", "Running deterministic AST, security, and taint analyzers...")
            with timer.measure("static_analysis"):
                static_out = await self.static_service.scan_target(
                    repository_id=repository_id,
                    resolved=resolved,
                    scan_mode=getattr(payload, "scan_mode", "standard"),
                    changed_files=getattr(payload, "changed_files", []),
                )
                analyzers_run.extend(static_out.analyzers_run)
                analyzer_statuses.extend(static_out.analyzer_statuses)
                parser_warnings.extend(
                    note for note in static_out.scanner_notes if "AST parser error" in note
                )
                scanner_notes.extend(static_out.scanner_notes)

                raw_static_combined: list[Any] = [*static_out.findings, *static_out.raw_items]
                grounded_static, _ = normalize_and_ground_findings(
                    raw_static_combined,
                    repository_id=repository_id,
                    resolved=resolved,
                    default_source_type="STATIC",
                    full_text=full_text,
                )
                static_grounded = self.static_service.filter_to_target_scope(
                    grounded_static,
                    resolved.target,
                )

        # 2. Execution Path / Program Slice Context
        graph_svc = BugGraphContextService(db=db)
        try:
            prog_slice = await graph_svc.build_program_slice(
                repository_id=repository_id,
                target_file_path=resolved.target.path,
                target_symbol_id=getattr(getattr(resolved, "resolved_symbol", None), "id", None),
                target_line=resolved.target.start_line,
                max_depth=2,
            )
        except Exception as slice_err:  # noqa: BLE001
            logger.warning("graph_slice_build_error", extra={"error": str(slice_err)})
            prog_slice = None

        slice_trace = prog_slice.dependency_trace if prog_slice else []
        slice_tests = prog_slice.associated_tests if prog_slice else []

        # 3. AI Defect Reasoning (optional, receives static findings & path context; degrades cleanly)
        raw_result: Any = []
        llm_rejected = 0
        status_val = "COMPLETED"
        revision = resolved.revision
        service_missing_ctx: list[str] = []
        raw_ai_items: list[Any] = []

        if payload.include_ai:
            ai_t0 = time.perf_counter()
            try:
                resolved_service = (
                    service
                    if service is not None
                    else _get_service(request, "bug_detection_service", "Bug detection")
                )
                method = (
                    resolved_service.detect_bugs
                    if hasattr(resolved_service, "detect_bugs")
                    else resolved_service
                )
                await _stage("generating_output", "Analyzing code with AI defect reasoning...")
                with timer.measure("llm_inference"):
                    raw_result = await _invoke_service_method(
                        method,
                        repository_id,
                        payload,
                        user_id=user_id,
                        db=db,
                        file_record=resolved.file_record,
                        extra_kwargs={
                            "context": resolved.intelligence_context,
                            "code_content": resolved.code_content,
                            "revision": resolved.revision,
                            "static_candidates": static_grounded,
                            "program_slice": slice_trace,
                            "full_text": full_text,
                            "skip_internal_static": True,
                            "_skip_engine_static": True,
                        },
                    )
                ai_ms = int((time.perf_counter() - ai_t0) * 1000)
                model_ver = (
                    raw_result.get("model_version")
                    if isinstance(raw_result, dict)
                    else getattr(resolved_service, "_model", None)
                )
                analyzers_run.append("AIReasoning")
                analyzer_statuses.append(
                    AnalyzerRunStatus(
                        analyzer="AIReasoning",
                        status="SUCCEEDED",
                        reason=None,
                        files_scanned=1,
                        duration_ms=ai_ms,
                        version=model_ver,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                ai_ms = int((time.perf_counter() - ai_t0) * 1000)
                is_outage, ai_status, ai_reason = _classify_ai_outage(exc)
                if payload.include_static and is_outage:
                    logger.warning(
                        "quick_scan_ai_degraded",
                        extra={
                            "repository_id": str(repository_id),
                            "status": ai_status,
                            "reason": ai_reason,
                        },
                    )
                    analyzer_statuses.append(
                        AnalyzerRunStatus(
                            analyzer="AIReasoning",
                            status=ai_status,
                            reason=ai_reason,
                            files_scanned=1,
                            duration_ms=ai_ms,
                        )
                    )
                    scanner_notes.append(
                        f"AI reasoning degraded ({ai_reason}); returning deterministic static findings."
                    )
                    raw_result = []
                else:
                    err_msg = exc.message if isinstance(exc, APIError) else redact(str(exc))
                    if payload.options.persist_run:
                        await run_db(
                            db,
                            record_run_fn,
                            request.app.state,
                            db,
                            run_id=run_id,
                            repository_id=repository_id,
                            user_id=user_id,
                            feature_type="detect_bugs",
                            status="FAILED",
                            target=resolved.target,
                            revision=resolved.revision,
                            error_message=err_msg,
                            prompt_id="bug_detection_system",
                        )
                    if isinstance(exc, APIError):
                        raise
                    raise APIError(
                        500,
                        ErrorCode.ANALYSIS_FAILED,
                        "Bug detection failed during execution.",
                        retryable=False,
                    ) from exc

        try:
            if isinstance(raw_result, BugDetectionResponse):
                run_id = raw_result.run_id or run_id
                status_val = raw_result.status
                revision = raw_result.revision or resolved.revision
                raw_ai_items = list(raw_result.findings)
                service_missing_ctx = list(raw_result.missing_context)
            elif isinstance(raw_result, dict):
                if "findings" not in raw_result and "status" not in raw_result:
                    raise ValueError("Bug detection dict result must contain 'findings'.")
                run_id = str(raw_result.get("run_id") or run_id)
                status_val = raw_result.get("status", "COMPLETED")
                revision = raw_result.get("revision") or resolved.revision
                raw_ai_items = list(raw_result.get("findings", []))
                service_missing_ctx = list(raw_result.get("missing_context", []))
                llm_rejected += int(raw_result.get("llm_rejected", 0) or 0)
            elif isinstance(raw_result, list):
                raw_ai_items = list(raw_result)
            else:
                parsed_resp = BugDetectionResponse.model_validate(raw_result)
                run_id = parsed_resp.run_id or run_id
                status_val = parsed_resp.status
                revision = parsed_resp.revision or resolved.revision
                raw_ai_items = list(parsed_resp.findings)
                service_missing_ctx = list(parsed_resp.missing_context)

            if status_val == "FAILED":
                if payload.options.persist_run:
                    await run_db(
                        db,
                        record_run_fn,
                        request.app.state,
                        db,
                        run_id=run_id,
                        repository_id=repository_id,
                        user_id=user_id,
                        feature_type="detect_bugs",
                        status="FAILED",
                        target=resolved.target,
                        revision=revision,
                        error_message="Bug detection scan failed.",
                        prompt_id="bug_detection_system",
                    )
                raise APIError(
                    500,
                    ErrorCode.ANALYSIS_FAILED,
                    "Bug detection scan failed.",
                    retryable=True,
                )

            await _stage("merging_findings", "Merging findings and validating counterevidence...")
            with timer.measure("grounding_and_ranking"):
                grounded_ai, dropped_ai = normalize_and_ground_findings(
                    raw_ai_items,
                    repository_id=repository_id,
                    resolved=resolved,
                    full_text=full_text,
                )
                llm_rejected += dropped_ai
                grounded_ai = self.static_service.filter_to_target_scope(grounded_ai, resolved.target)

                # If an external test service returned STATIC items while include_static=False, filter handles below
                merged_findings = merge_and_deduplicate_findings([*static_grounded, *grounded_ai])

                extracted_guards = (
                    getattr(resolved.intelligence_context, "project_rules", [])
                    if resolved.intelligence_context
                    else []
                )
                enriched_findings: list[BugFinding] = []
                refuted_findings: list[BugFinding] = []
                for f in merged_findings:
                    val_res = self.validation_service.validate_candidate(
                        title=f.title,
                        category=str(f.category),
                        evidence=f.evidence,
                        source_type=str(f.source_type),
                        rule_id=f.rule_id,
                        guards=extracted_guards,
                        associated_tests=slice_tests,
                        missing_context=resolved.missing_context,
                        has_dependency_trace=bool(slice_trace),
                        reproduction_status=getattr(f, "reproduction_status", "NOT_TESTED") or "NOT_TESTED",
                    )
                    ver_state, finding_cls, ev_level = self.verification_engine.evaluate_static(
                        source_type=str(f.source_type),
                        category=str(f.category),
                        validation_result=val_res,
                        dependency_trace=f.dependency_trace or slice_trace,
                        reproduction_status=getattr(f, "reproduction_status", "NOT_TESTED") or "NOT_TESTED",
                        provenance=f.provenance,
                        is_uncertain=f.is_uncertain,
                    )
                    enriched = f.model_copy(
                        update={
                            "dependency_trace": f.dependency_trace or slice_trace,
                            "counterevidence": f.counterevidence or val_res.counterevidence,
                            "evidence_level": ev_level,
                            "verification_state": ver_state.value,
                            "finding_class": f.finding_class or finding_cls.value,
                        }
                    )
                    if val_res.is_refuted:
                        refuted_findings.append(enriched)
                    else:
                        enriched_findings.append(enriched)

                ranked_findings = filter_and_rank_findings(
                    enriched_findings,
                    min_severity=payload.min_severity,
                    include_static=payload.include_static,
                    include_ai=payload.include_ai,
                )
                ranked_refuted = filter_and_rank_findings(
                    refuted_findings,
                    min_severity=payload.min_severity,
                    include_static=payload.include_static,
                    include_ai=payload.include_ai,
                )
        except APIError:
            raise
        except (ValidationError, ValueError, TypeError) as exc:
            logger.error("detect_bugs_output_schema_invalid", extra={"error": str(exc)})
            if payload.options.persist_run:
                await run_db(
                    db,
                    record_run_fn,
                    request.app.state,
                    db,
                    run_id=run_id,
                    repository_id=repository_id,
                    user_id=user_id,
                    feature_type="detect_bugs",
                    status="FAILED",
                    target=resolved.target,
                    revision=revision,
                    error_message="Bug detection service returned an invalid output schema.",
                    prompt_id="bug_detection_system",
                )
            raise APIError(
                500,
                ErrorCode.ANALYSIS_FAILED,
                "Bug detection service returned an invalid output schema.",
                retryable=False,
            ) from exc

        ranked_findings = assign_persistent_finding_ids(ranked_findings, run_id)
        ranked_refuted = assign_persistent_finding_ids(ranked_refuted, run_id)
        static_count = sum(1 for f in ranked_findings if f.source_type in ("STATIC", "COMBINED"))
        ai_count = sum(1 for f in ranked_findings if f.source_type in ("AI", "COMBINED"))
        merged_missing = list(
            dict.fromkeys([*resolved.missing_context, *parser_warnings, *service_missing_ctx])
        )

        ctx_tokens = getattr(resolved.intelligence_context, "total_tokens", None) if resolved else None
        raw_in_tokens = (
            raw_result.get("input_tokens")
            if isinstance(raw_result, dict)
            else getattr(raw_result, "input_tokens", None)
        )
        raw_out_tokens = (
            raw_result.get("output_tokens")
            if isinstance(raw_result, dict)
            else getattr(raw_result, "output_tokens", None)
        )
        prompt_tokens = raw_in_tokens or (ctx_tokens or 0)
        completion_tokens = raw_out_tokens or len(ranked_findings) * 50
        timer.record_tokens(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            context_utilized=ctx_tokens,
        )
        stage_metrics = timer.finish().to_dict()
        stage_metrics["llm_rejected"] = llm_rejected

        completeness = compute_completeness(analyzer_statuses)
        status_schemas = [
            AnalyzerRunStatusSchema.model_validate(s) for s in analyzer_statuses
        ]

        response = BugDetectionResponse(
            run_id=run_id,
            repository_id=str(repository_id),
            status=status_val,
            target=resolved.target,
            revision=revision,
            findings=ranked_findings,
            refuted=ranked_refuted,
            total_findings=len(ranked_findings),
            static_findings_count=static_count,
            ai_findings_count=ai_count,
            missing_context=merged_missing,
            source_analyzed=True,
            source_provenance=(
                getattr(resolved, "source_provenance", None)
                or ("db_chunk" if resolved.code_content else "none")
            ),
            analyzers_run=list(dict.fromkeys(analyzers_run)),
            analyzer_statuses=status_schemas,
            completeness=completeness,
            scanner_notes=list(dict.fromkeys(scanner_notes)),
            stage_metrics=stage_metrics,
        )
        response = BugDetectionResponse.model_validate(redact_obj(response.model_dump(mode="json")))

        if payload.options.persist_run:
            persistence = await run_db(
                db,
                record_run_fn,
                request.app.state,
                db,
                run_id=response.run_id,
                repository_id=repository_id,
                user_id=user_id,
                feature_type="detect_bugs",
                status=response.status,
                target=response.target,
                revision=response.revision,
                result_payload=response.model_dump(mode="json"),
                findings=[f.model_dump(mode="json") for f in response.findings],
                findings_count=len(response.findings),
                prompt_id="bug_detection_system",
            )
            if persistence is not None and getattr(persistence, "fell_back_to_memory", False):
                response = response.model_copy(
                    update={
                        "scanner_notes": list(
                            dict.fromkeys(
                                [
                                    *response.scanner_notes,
                                    "Run history fell back to in-memory storage; database persistence failed.",
                                ]
                            )
                        )
                    }
                )

        return response
