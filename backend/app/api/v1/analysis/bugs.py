"""
Bug Detection API endpoint (POST /api/v1/repositories/{repository_id}/detect-bugs).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import inspect
import logging
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.api.v1.analysis.common import (
    assign_persistent_finding_ids,
    ANALYSIS_ERROR_RESPONSES,
    _get_service,
    _invoke_service_method,
    _owned_repository_async,
    _request_user_id,
    fresh_analysis_session,
    make_sse_response,
    stream_analysis_events,
)
from app.api.v1.dependencies import ensure_min_role
from app.core.database import get_db, run_db
from app.models.user import UserRole
from app.core.errors import APIError, ErrorCode
from app.core.secret_redaction import redact, redact_obj
from app.core.stage_metrics import StageExecutionTimer
from app.schemas.analysis import (
    BugDetectionRequest,
    BugDetectionResponse,
    BugFinding,
)
from app.services.bug_detection_orchestrator import (
    BuiltinStaticBugScanner,
    filter_and_rank_findings,
    merge_and_deduplicate_findings,
    normalize_and_ground_findings,
    resolve_bug_target_and_build_context_async,
)
from app.services.explanation_orchestrator import (
    record_analysis_run,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["analysis"])


async def _execute_detect_bugs_pipeline(
    repository_id: UUID,
    payload: BugDetectionRequest,
    request: Request,
    db: Session,
    *,
    service: Any | None = None,
    on_stage: Callable[[str, str], Awaitable[None]] | None = None,
) -> BugDetectionResponse:
    """Execute the Week 2 Day 3 Dedicated Bug Detection pipeline."""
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
            scanner_notes=[],
            stage_metrics=stage_metrics,
        )
        insufficient_response = BugDetectionResponse.model_validate(
            redact_obj(insufficient_response.model_dump(mode="json"))
        )
        if payload.options.persist_run:
            await run_db(
                db,
                record_analysis_run,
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
    try:
        if not payload.include_ai:
            # Static-only scan: don't spend LLM tokens (or fail on a provider
            # outage / unconfigured AI service) when AI analysis is disabled.
            raw_result: Any = []
        else:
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
            analyzers_run.append("AIReasoning")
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
                        "skip_internal_static": True,
                        "_skip_engine_static": True,
                    },
                )
    except APIError as exc:
        if payload.options.persist_run:
            await run_db(
                db,
                record_analysis_run,
                request.app.state,
                db,
                run_id=run_id,
                repository_id=repository_id,
                user_id=user_id,
                feature_type="detect_bugs",
                status="FAILED",
                target=resolved.target,
                revision=resolved.revision,
                error_message=exc.message,
                prompt_id="bug_detection_system",
            )
        raise
    except Exception as exc:
        safe_err = redact(str(exc))
        if payload.options.persist_run:
            await run_db(
                db,
                record_analysis_run,
                request.app.state,
                db,
                run_id=run_id,
                repository_id=repository_id,
                user_id=user_id,
                feature_type="detect_bugs",
                status="FAILED",
                target=resolved.target,
                revision=resolved.revision,
                error_message=safe_err,
                prompt_id="bug_detection_system",
            )
        raise APIError(
            500,
            ErrorCode.ANALYSIS_FAILED,
            "Bug detection failed during execution.",
            retryable=False,
        ) from exc

    extra_static_raw: list[Any] = []
    parser_warnings: list[str] = []
    scanner_notes: list[str] = []
    if payload.include_static:
        await _stage("running_static_rules", "Running static AST, security, and taint rules...")
        with timer.measure("static_analysis"):
            scan_source = getattr(resolved, "static_scan_content", None) or resolved.code_content

            ext_scanner = getattr(request.app.state, "static_bug_scanner", None)
            if ext_scanner is not None:
                scan_fn = getattr(ext_scanner, "scan", ext_scanner)
                if callable(scan_fn):
                    try:
                        if inspect.iscoroutinefunction(scan_fn):
                            ext_res = await scan_fn(
                                repository_id=repository_id,
                                file_path=resolved.target.path,
                                code_content=scan_source,
                                target=resolved.target,
                            )
                        else:
                            ext_res = await asyncio.to_thread(
                                scan_fn,
                                repository_id=repository_id,
                                file_path=resolved.target.path,
                                code_content=scan_source,
                                target=resolved.target,
                            )
                        if inspect.isawaitable(ext_res):
                            ext_res = await ext_res
                        if isinstance(ext_res, dict):
                            extra_static_raw.extend(ext_res.get("findings", []))
                        elif isinstance(ext_res, list):
                            extra_static_raw.extend(ext_res)
                        analyzers_run.append(type(ext_scanner).__name__)
                    except Exception as exc:
                        safe_err = redact(str(exc))[:200] or type(exc).__name__
                        logger.warning("external_static_scanner_error", extra={"error": safe_err})
                        err_note = f"External static scanner failed: {safe_err}"
                        parser_warnings.append("External static scanner encountered an error.")
                        scanner_notes.append(err_note)

            if scan_source:
                scanner = BuiltinStaticBugScanner()
                builtin_items, builtin_warns = await asyncio.to_thread(
                    scanner.scan,
                    file_path=resolved.target.path,
                    code_content=scan_source,
                    language=(resolved.file_record.language if resolved.file_record else "Python") or "Python",
                    base_start_line=resolved.target.start_line or 1,
                    revision=resolved.revision,
                    repository_id=str(repository_id),
                )
                extra_static_raw.extend(builtin_items)
                parser_warnings.extend(builtin_warns)
                analyzers_run.append("BuiltinStaticBugScanner")

                # Phase 3 Hybrid Candidate Discovery (Taint, Config, Change-risk)
                try:
                    from app.services.bug_candidate_discovery import BugCandidateDiscoveryService
                    discovery_svc = BugCandidateDiscoveryService()
                    discovered_cands = await asyncio.to_thread(
                        discovery_svc.discover_candidates,
                        file_path=resolved.target.path,
                        code_content=scan_source,
                        language=(resolved.file_record.language if resolved.file_record else "Python") or "Python",
                        scan_mode=getattr(payload, "scan_mode", "standard"),
                        changed_files=getattr(payload, "changed_files", []),
                        repository_id=repository_id,
                    )
                    for cand in discovered_cands:
                        extra_static_raw.append(cand.to_dict())
                    disc_analyzers = getattr(discovery_svc, "analyzers_run", None)
                    if callable(disc_analyzers):
                        import inspect as _inspect

                        sig_params = _inspect.signature(disc_analyzers).parameters
                        disc_kwargs: dict[str, Any] = {}
                        if "language" in sig_params:
                            disc_kwargs["language"] = getattr(resolved.file_record, "language", None)
                        if "scan_mode" in sig_params:
                            disc_kwargs["scan_mode"] = getattr(payload, "scan_mode", "standard")
                        if "changed_files" in sig_params:
                            disc_kwargs["changed_files"] = list(getattr(payload, "changed_files", None) or [])
                        analyzers_run.extend(list(disc_analyzers(resolved.target.path, **disc_kwargs)))
                    elif isinstance(disc_analyzers, (list, tuple, set)):
                        analyzers_run.extend(list(disc_analyzers))
                    else:
                        analyzers_run.extend(
                            [
                                "StaticBugScanner",
                                "TaintAnalyzer",
                                "MultiLangSecurityScanner",
                                "GitleaksCLI"
                                if discovery_svc.gitleaks_runner.is_available()
                                else "GitleaksBuiltin",
                            ]
                        )
                        if discovery_svc.semgrep_runner.is_available():
                            analyzers_run.append("Semgrep")
                        analyzers_run.append(
                            "OSVScanner"
                            if discovery_svc.osv_runner.is_available()
                            else "OSVBuiltinAdvisory"
                        )
                    scanner_notes.extend(discovery_svc.scanner_availability_notes(resolved.target.path))
                    scanner_notes.extend(getattr(discovery_svc, "last_discovery_failures", []) or [])
                except Exception as cand_exc:
                    safe_cand_err = redact(str(cand_exc))[:200] or type(cand_exc).__name__
                    logger.warning("candidate_discovery_error", extra={"error": safe_cand_err})
                    scanner_notes.append(f"Candidate discovery failed: {safe_cand_err}")

    status_val = "COMPLETED"
    revision = resolved.revision
    service_missing_ctx: list[str] = []
    try:
        if isinstance(raw_result, BugDetectionResponse):
            run_id = raw_result.run_id or run_id
            status_val = raw_result.status
            revision = raw_result.revision or resolved.revision
            raw_findings_list: list[Any] = list(raw_result.findings)
            service_missing_ctx = list(raw_result.missing_context)
        elif isinstance(raw_result, dict):
            if "findings" not in raw_result and "status" not in raw_result:
                raise ValueError("Bug detection dict result must contain 'findings'.")
            run_id = str(raw_result.get("run_id") or run_id)
            status_val = raw_result.get("status", "COMPLETED")
            revision = raw_result.get("revision") or resolved.revision
            raw_findings_list = list(raw_result.get("findings", []))
            service_missing_ctx = list(raw_result.get("missing_context", []))
        elif isinstance(raw_result, list):
            raw_findings_list = list(raw_result)
        else:
            parsed_resp = BugDetectionResponse.model_validate(raw_result)
            run_id = parsed_resp.run_id or run_id
            status_val = parsed_resp.status
            revision = parsed_resp.revision or resolved.revision
            raw_findings_list = list(parsed_resp.findings)
            service_missing_ctx = list(parsed_resp.missing_context)

        if status_val == "FAILED":
            if payload.options.persist_run:
                await run_db(
                    db,
                    record_analysis_run,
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
            grounded_service, _ = normalize_and_ground_findings(
                raw_findings_list,
                repository_id=repository_id,
                resolved=resolved,
            )
            grounded_static, _ = normalize_and_ground_findings(
                extra_static_raw,
                repository_id=repository_id,
                resolved=resolved,
                default_source_type="STATIC",
            )
            merged_findings = merge_and_deduplicate_findings([*grounded_static, *grounded_service])

            # Phase 2 & 4: Graph slice & Counterevidence Validation
            from app.services.bug_graph_context_service import BugGraphContextService
            from app.services.bug_validation_service import BugValidationService

            graph_svc = BugGraphContextService(db=db)
            val_svc = BugValidationService()

            try:
                prog_slice = await graph_svc.build_program_slice(
                    repository_id=repository_id,
                    target_file_path=resolved.target.path,
                    target_symbol_id=getattr(getattr(resolved, "resolved_symbol", None), "id", None),
                    target_line=resolved.target.start_line,
                    max_depth=2,
                )
            except Exception as slice_err:
                logger.warning("graph_slice_build_error", extra={"error": str(slice_err)})
                prog_slice = None

            extracted_guards = getattr(resolved.intelligence_context, "project_rules", []) if resolved.intelligence_context else []
            slice_trace = prog_slice.dependency_trace if prog_slice else []
            slice_tests = prog_slice.associated_tests if prog_slice else []

            enriched_findings: list[BugFinding] = []
            refuted_findings: list[BugFinding] = []
            for f in merged_findings:
                val_res = val_svc.validate_candidate(
                    title=f.title,
                    category=str(f.category),
                    evidence=f.evidence,
                    source_type=str(f.source_type),
                    guards=extracted_guards,
                    associated_tests=slice_tests,
                    missing_context=resolved.missing_context,
                    has_dependency_trace=bool(slice_trace),
                    reproduction_status=getattr(f, "reproduction_status", "NOT_TESTED") or "NOT_TESTED",
                )
                enriched = f.model_copy(
                    update={
                        "dependency_trace": f.dependency_trace or slice_trace,
                        "counterevidence": f.counterevidence or val_res.counterevidence,
                        "evidence_level": val_res.evidence_level,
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
                record_analysis_run,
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
    static_count = sum(
        1 for f in ranked_findings if f.source_type in ("STATIC", "COMBINED")
    )
    ai_count = sum(
        1 for f in ranked_findings if f.source_type in ("AI", "COMBINED")
    )
    merged_missing = list(
        dict.fromkeys([*resolved.missing_context, *parser_warnings, *service_missing_ctx])
    )

    ctx_tokens = getattr(resolved.intelligence_context, "total_tokens", None) if resolved else None
    prompt_tokens = getattr(raw_result, "input_tokens", None) or (ctx_tokens or 0)
    completion_tokens = getattr(raw_result, "output_tokens", None) or len(ranked_findings) * 50
    timer.record_tokens(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, context_utilized=ctx_tokens)
    stage_metrics = timer.finish().to_dict()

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
        scanner_notes=list(dict.fromkeys(scanner_notes)),
        stage_metrics=stage_metrics,
    )
    response = BugDetectionResponse.model_validate(redact_obj(response.model_dump(mode="json")))

    if payload.options.persist_run:
        persistence = await run_db(
            db,
            record_analysis_run,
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


@router.post(
    "/repositories/{repository_id}/detect-bugs",
    response_model=BugDetectionResponse,
    responses=ANALYSIS_ERROR_RESPONSES,
    summary="Detect potential bugs using static analysis and AI reasoning",
    description=(
        "Scan an authorized repository file, symbol, or line range using deterministic AST/static rules "
        "and AI defect reasoning. Merges overlapping findings into `COMBINED`, redacts secret values, "
        "and ranks findings by severity."
    ),
)
async def detect_bugs(
    repository_id: UUID,
    payload: BugDetectionRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> BugDetectionResponse:
    """Execute the Week 2 Day 3 Dedicated Bug Detection pipeline."""
    return await _execute_detect_bugs_pipeline(repository_id, payload, request, db)


@router.post(
    "/repositories/{repository_id}/detect-bugs/stream",
    summary="Stream stage progress and result for bug detection via Server-Sent Events",
    responses={**ANALYSIS_ERROR_RESPONSES, 200: {"content": {"text/event-stream": {}}}},
)
async def detect_bugs_stream(
    repository_id: UUID,
    payload: BugDetectionRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Stream real-time stage progress events followed by the final BugDetectionResponse."""
    ensure_min_role(request, UserRole.DEVELOPER)
    await _owned_repository_async(repository_id, request, db)
    service = (
        _get_service(request, "bug_detection_service", "Bug detection")
        if payload.include_ai
        else None
    )

    async def _run(emit_stage: Callable[[str, str], Awaitable[None]]) -> BugDetectionResponse:
        with fresh_analysis_session(request) as stream_db:
            return await _execute_detect_bugs_pipeline(
                repository_id,
                payload,
                request,
                stream_db,
                service=service,
                on_stage=emit_stage,
            )

    return make_sse_response(stream_analysis_events(_run))

