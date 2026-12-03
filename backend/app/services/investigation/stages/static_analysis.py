"""Deterministic Static Analysis Service (Phase 1 / §7.2)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from app.core.secret_redaction import redact
from app.schemas.analysis import AnalysisTarget, BugFinding
from app.services.bug_candidate_discovery import BugCandidateDiscoveryService
from app.services.bug_detection_orchestrator import BuiltinStaticBugScanner, ResolvedExplanationTarget
from app.services.investigation.fingerprints import fingerprint, rule_family
from app.services.investigation.models import AnalyzerRunStatus
from scanner.builtin_rules import BUILTIN_RULES_VERSION


class AnalyzerUnavailable(RuntimeError):
    """Raised when an optional analyzer binary or dependency is not available."""


@dataclass
class StaticAnalysisOutput:
    """Raw candidates and analyzer execution statuses collected by StaticCandidateService."""

    findings: list[BugFinding]
    raw_items: list[dict[str, Any]]
    analyzer_statuses: list[AnalyzerRunStatus]
    analyzers_run: list[str]
    scanner_notes: list[str]
    discovery_failures: list[str]


def _filter_finding_to_scope(
    finding: BugFinding,
    *,
    scope_start: int | None,
    scope_end: int | None,
    target_path: str,
) -> bool:
    """Keep findings belonging to the requested line scope after full-file analysis."""
    if scope_start is None and scope_end is None:
        return True
    ref = finding.source_reference
    if ref.file_path != target_path:
        return True
    if ref.start_line is None:
        return True
    f_start = ref.start_line
    f_end = ref.end_line if ref.end_line is not None else f_start
    s_lo = scope_start or 1
    s_hi = scope_end if scope_end is not None else f_end
    return not (f_end < s_lo or f_start > s_hi)


class StaticCandidateService:
    """Runs builtin rules and discovery analyzers once per full unredacted file."""

    def __init__(
        self,
        *,
        builtin_scanner: BuiltinStaticBugScanner | None = None,
        discovery_service: BugCandidateDiscoveryService | None = None,
        analyzer_timeout_s: float = 15.0,
    ) -> None:
        self.builtin_scanner = builtin_scanner or BuiltinStaticBugScanner()
        self.discovery_service = discovery_service or BugCandidateDiscoveryService()
        self.analyzer_timeout_s = analyzer_timeout_s

    async def _run_timed(
        self,
        name: str,
        fn: Callable[[], Any],
        *,
        files_scanned: int = 1,
        version: str | None = None,
    ) -> tuple[Any, AnalyzerRunStatus]:
        t0 = time.perf_counter()
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(fn),
                timeout=self.analyzer_timeout_s,
            )
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            return result, AnalyzerRunStatus(
                analyzer=name,
                status="SUCCEEDED",
                reason=None,
                files_scanned=files_scanned,
                duration_ms=elapsed_ms,
                version=version,
            )
        except asyncio.TimeoutError:
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            return None, AnalyzerRunStatus(
                analyzer=name,
                status="TIMED_OUT",
                reason=f"Timed out after {self.analyzer_timeout_s:.1f}s",
                files_scanned=files_scanned,
                duration_ms=elapsed_ms,
                version=version,
            )
        except AnalyzerUnavailable as exc:
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            return None, AnalyzerRunStatus(
                analyzer=name,
                status="SKIPPED",
                reason=redact(str(exc))[:300],
                files_scanned=0,
                duration_ms=elapsed_ms,
                version=version,
            )
        except Exception as exc:  # noqa: BLE001
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            return None, AnalyzerRunStatus(
                analyzer=name,
                status="FAILED",
                reason=redact(str(exc))[:300] or type(exc).__name__,
                files_scanned=files_scanned,
                duration_ms=elapsed_ms,
                version=version,
            )

    async def scan_target(
        self,
        *,
        repository_id: UUID,
        resolved: ResolvedExplanationTarget,
        scan_mode: str = "standard",
        changed_files: Sequence[str] | None = None,
    ) -> StaticAnalysisOutput:
        """Analyze the full unredacted file when available, preserving file-absolute line numbers."""
        file_path = resolved.target.path
        lang = resolved.file_record.language if resolved.file_record else "Python"
        full_text = getattr(resolved, "_full_text_unredacted", None)

        if full_text:
            scan_code = full_text
            base_line = 1
        else:
            scan_code = (
                getattr(resolved, "static_scan_content", None)
                or resolved.intelligence_context.target.content
            )
            base_line = resolved.target.start_line or resolved.intelligence_context.target.start_line or 1

        if not scan_code or not scan_code.strip():
            return StaticAnalysisOutput(
                findings=[],
                raw_items=[],
                analyzer_statuses=[
                    AnalyzerRunStatus(
                        analyzer="StaticCandidateService",
                        status="SKIPPED",
                        reason="Empty source content",
                        files_scanned=0,
                        duration_ms=0,
                    )
                ],
                analyzers_run=[],
                scanner_notes=[],
                discovery_failures=[],
            )

        builtin_out, builtin_status = await self._run_timed(
            "BuiltinStaticBugScanner",
            lambda: self.builtin_scanner.scan(
                file_path=file_path,
                code_content=scan_code,
                language=lang or "Python",
                base_start_line=base_line,
                revision=resolved.revision,
                repository_id=str(repository_id),
            ),
            files_scanned=1,
            version=BUILTIN_RULES_VERSION,
        )

        builtin_findings: list[BugFinding] = []
        notes: list[str] = []
        if builtin_out is not None:
            b_findings, b_warnings = builtin_out
            builtin_findings.extend(b_findings)
            notes.extend(b_warnings)
        elif builtin_status.reason:
            notes.append(f"BuiltinStaticBugScanner {builtin_status.status.lower()}: {builtin_status.reason}")

        disc_out, disc_wrapper_status = await self._run_timed(
            "DiscoverySuite",
            lambda: self.discovery_service.discover_candidates_with_status(
                file_path=file_path,
                code_content=scan_code,
                language=lang or "Python",
                scan_mode=scan_mode,
                changed_files=changed_files,
                repository_id=repository_id,
                line_offset=base_line,
            ),
            files_scanned=1,
        )

        raw_items: list[dict[str, Any]] = []
        analyzer_statuses: list[AnalyzerRunStatus] = [builtin_status]
        discovery_failures: list[str] = []
        analyzers_run: list[str] = ["BuiltinStaticBugScanner"]

        if disc_out is not None:
            candidates, disc_statuses = disc_out
            analyzer_statuses.extend(disc_statuses)
            notes.extend(self.discovery_service.scanner_availability_notes(file_path))
            discovery_failures.extend(self.discovery_service.last_discovery_failures)
            notes.extend(self.discovery_service.last_discovery_failures)
            analyzers_run.extend(
                s.analyzer for s in disc_statuses if s.status == "SUCCEEDED"
            )
            for cand in candidates:
                c_dict = cand.to_dict()
                fam = rule_family(c_dict.get("rule_id"), c_dict.get("category"))
                sym = (
                    (c_dict.get("metadata") or {}).get("enclosing_symbol")
                    or resolved.target.symbol
                )
                c_dict.setdefault(
                    "fingerprint",
                    fingerprint(
                        repository_id,
                        c_dict.get("file_path") or file_path,
                        sym,
                        fam,
                        c_dict.get("evidence") or c_dict.get("rule_id") or "",
                    ),
                )
                raw_items.append(c_dict)
        else:
            analyzer_statuses.append(disc_wrapper_status)
            if disc_wrapper_status.reason:
                msg = f"DiscoverySuite {disc_wrapper_status.status.lower()}: {disc_wrapper_status.reason}"
                discovery_failures.append(msg)
                notes.append(msg)

        stamped_builtins: list[BugFinding] = []
        for bf in builtin_findings:
            if not bf.fingerprint:
                fam = rule_family(bf.rule_id, str(bf.category))
                fp = fingerprint(
                    repository_id,
                    bf.source_reference.file_path,
                    bf.source_reference.symbol_name or resolved.target.symbol,
                    fam,
                    bf.evidence,
                )
                stamped_builtins.append(bf.model_copy(update={"fingerprint": fp}))
            else:
                stamped_builtins.append(bf)
        builtin_findings = stamped_builtins

        return StaticAnalysisOutput(
            findings=builtin_findings,
            raw_items=raw_items,
            analyzer_statuses=analyzer_statuses,
            analyzers_run=list(dict.fromkeys(analyzers_run)),
            scanner_notes=list(dict.fromkeys(notes)),
            discovery_failures=discovery_failures,
        )

    @staticmethod
    def filter_to_target_scope(
        findings: list[BugFinding],
        target: AnalysisTarget,
    ) -> list[BugFinding]:
        """Drop findings outside requested range/symbol scope after full-file analysis."""
        if target.type == "file" and target.start_line is None and target.end_line is None:
            return findings
        return [
            f
            for f in findings
            if _filter_finding_to_scope(
                f,
                scope_start=target.start_line,
                scope_end=target.end_line,
                target_path=target.path,
            )
        ]
