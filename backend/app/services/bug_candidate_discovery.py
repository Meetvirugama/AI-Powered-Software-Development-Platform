"""Hybrid Candidate Discovery Service for Bug Detection.

Part of Phase 3: Hybrid Candidate Discovery & Rule Registry (task.md).
Coordinates inexpensive, deterministic analyzers (AST rules, taint analysis,
configuration checks, and change-risk heuristics) to produce normalized BugCandidates.
"""

from __future__ import annotations

import logging
from pathlib import Path
import re
import tempfile
import textwrap
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence
from uuid import UUID

from app.core.secret_redaction import redact
from app.services.investigation.models import AnalyzerRunStatus

from scanner.gitleaks_runner import GitleaksRunner
from scanner.multilang_security_scanner import MultiLangSecurityScanner
from scanner.osv_runner import OSVScannerRunner
from scanner.rule_registry import RuleRegistry
from scanner.semgrep_runner import SemgrepRunner
from scanner.static_bug_scanner import StaticBugScanner
from scanner.taint_analyzer import TaintAnalyzer

logger = logging.getLogger(__name__)


@dataclass
class BugCandidate:
    """Normalized defect candidate discovered during Stage B."""
    candidate_id: str
    rule_id: str
    file_path: str
    start_line: int
    end_line: int
    category: str  # "security", "null_safety", "resource_leak", "boundary_condition", "unhandled_exception", "configuration", "logic_error"
    severity: str  # "CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"
    evidence: str
    source_type: str  # "STATIC", "TAINT", "CONFIG", "CHANGE_RISK"
    confidence: str = "high"
    remediation: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Convert candidate to standard dictionary representation."""
        return {
            "candidate_id": self.candidate_id,
            "rule_id": self.rule_id,
            "file_path": self.file_path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "category": self.category,
            "severity": self.severity,
            "evidence": self.evidence,
            "source_type": self.source_type,
            "confidence": self.confidence,
            "remediation": self.remediation,
            "metadata": self.metadata,
        }


class BugCandidateDiscoveryService:
    """Combines deterministic AST rules, taint analyzer, multi-language security rules,
    Semgrep CE, OSV dependency analysis, Gitleaks secrets, config checks, and change-risk analysis."""

    def __init__(
        self,
        static_scanner: StaticBugScanner | None = None,
        taint_analyzer: TaintAnalyzer | None = None,
        rule_registry: RuleRegistry | None = None,
        semgrep_runner: SemgrepRunner | None = None,
        multilang_scanner: MultiLangSecurityScanner | None = None,
        osv_runner: OSVScannerRunner | None = None,
        gitleaks_runner: GitleaksRunner | None = None,
    ) -> None:
        """Initialize candidate discovery service with configured scanners."""
        self.static_scanner = static_scanner or StaticBugScanner()
        self.taint_analyzer = taint_analyzer or TaintAnalyzer()
        self.rule_registry = rule_registry or RuleRegistry.get_instance()
        self.semgrep_runner = semgrep_runner or SemgrepRunner()
        self.multilang_scanner = multilang_scanner or MultiLangSecurityScanner()
        self.osv_runner = osv_runner or OSVScannerRunner()
        self.gitleaks_runner = gitleaks_runner or GitleaksRunner()
        self.last_discovery_failures: list[str] = []
        self.last_analyzer_statuses: list[AnalyzerRunStatus] = []

    @staticmethod
    def _apply_line_offset(candidates: list[BugCandidate], line_offset: int) -> None:
        """Shift 1-based snippet line numbers into file-absolute coordinates when scanning a slice."""
        if line_offset <= 1:
            return
        shift = line_offset - 1
        for cand in candidates:
            cand.start_line += shift
            cand.end_line += shift
            if isinstance(cand.metadata, dict):
                for loc_key in ("source", "sink"):
                    loc = cand.metadata.get(loc_key)
                    if isinstance(loc, dict) and isinstance(loc.get("line"), int):
                        loc["line"] += shift

    def _run_discovery_step(
        self,
        analyzer_name: str,
        fn: Callable[[], list[BugCandidate]],
        *,
        version: str | None = None,
        line_offset: int = 1,
    ) -> tuple[list[BugCandidate], AnalyzerRunStatus]:
        """Run one discovery analyzer without letting its failure discard sibling results."""
        t0 = time.perf_counter()
        try:
            step_cands = fn()
            self._apply_line_offset(step_cands, line_offset)
            duration_ms = int((time.perf_counter() - t0) * 1000)
            return step_cands, AnalyzerRunStatus(
                analyzer=analyzer_name,
                status="SUCCEEDED",
                reason=None,
                files_scanned=1,
                duration_ms=duration_ms,
                version=version,
            )
        except Exception as exc:  # noqa: BLE001 - captured in last_discovery_failures & status
            duration_ms = int((time.perf_counter() - t0) * 1000)
            safe_err = redact(str(exc))[:200] or type(exc).__name__
            logger.warning(
                "candidate_discovery_analyzer_failed",
                extra={"analyzer": analyzer_name, "error": safe_err},
            )
            self.last_discovery_failures.append(f"{analyzer_name} failed: {safe_err}")
            return [], AnalyzerRunStatus(
                analyzer=analyzer_name,
                status="FAILED",
                reason=safe_err,
                files_scanned=1,
                duration_ms=duration_ms,
                version=version,
            )

    def discover_candidates_with_status(
        self,
        *,
        file_path: str,
        code_content: str,
        language: str = "python",
        scan_mode: str = "standard",  # "quick" | "standard" | "deep" | "change"
        changed_files: Sequence[str] | None = None,
        repository_id: UUID | None = None,
        workspace_root: str | None = None,
        line_offset: int = 1,
    ) -> tuple[list[BugCandidate], list[AnalyzerRunStatus]]:
        """Run all applicable deterministic analyzers once and return `(candidates, analyzer_statuses)`."""
        self.last_discovery_failures = []
        self.last_analyzer_statuses = []
        if not code_content or not code_content.strip():
            return [], []

        candidates: list[BugCandidate] = []
        statuses: list[AnalyzerRunStatus] = []

        # 1. Deterministic AST Bug Scanning (Python / multi-language AST)
        step_cands, step_status = self._run_discovery_step(
            "ASTBugAnalyzer",
            lambda: self._discover_ast_candidates(code_content, file_path),
            line_offset=line_offset,
        )
        candidates.extend(step_cands)
        statuses.append(step_status)

        # 2. Source-to-Sink Taint Analysis (Security)
        step_cands, step_status = self._run_discovery_step(
            "TaintAnalyzer",
            lambda: self._discover_taint_candidates(code_content, file_path, language),
            line_offset=line_offset,
        )
        candidates.extend(step_cands)
        statuses.append(step_status)

        # 3. Multi-Language Security Scanning (JS/TS, Go, Java)
        if self._is_multilang_applicable(file_path, language):
            step_cands, step_status = self._run_discovery_step(
                "MultiLangSecurityScanner",
                lambda: self._discover_multilang_candidates(code_content, file_path, language),
                line_offset=line_offset,
            )
            candidates.extend(step_cands)
            statuses.append(step_status)
        else:
            statuses.append(
                AnalyzerRunStatus(
                    analyzer="MultiLangSecurityScanner",
                    status="SKIPPED",
                    reason=f"Not applicable to '{language or Path(file_path).suffix or file_path}'",
                    files_scanned=0,
                    duration_ms=0,
                )
            )

        # 4. Semgrep CE Deterministic Security Engine
        if self.semgrep_runner.is_available() is True:
            step_cands, step_status = self._run_discovery_step(
                "Semgrep",
                lambda: self._discover_semgrep_candidates(code_content, file_path, workspace_root),
                line_offset=line_offset,
            )
            candidates.extend(step_cands)
            statuses.append(step_status)
        else:
            statuses.append(
                AnalyzerRunStatus(
                    analyzer="Semgrep",
                    status="SKIPPED",
                    reason="Semgrep CLI is not installed on this server",
                    files_scanned=0,
                    duration_ms=0,
                )
            )

        # 5. OSV-Scanner Dependency Analysis (for lockfiles / dependency manifests)
        is_manifest = Path(file_path).name.lower() in self._DEPENDENCY_MANIFESTS
        if is_manifest:
            osv_name = "OSVScanner" if self.osv_runner.is_available() is True else "OSVBuiltin"
            step_cands, step_status = self._run_discovery_step(
                osv_name,
                lambda: self._discover_osv_candidates(code_content, file_path),
                line_offset=line_offset,
            )
            candidates.extend(step_cands)
            statuses.append(step_status)
        else:
            statuses.append(
                AnalyzerRunStatus(
                    analyzer="OSVScanner",
                    status="SKIPPED",
                    reason="Not a dependency manifest",
                    files_scanned=0,
                    duration_ms=0,
                )
            )

        # 6. Gitleaks Secret Detection with strict redaction
        if self.gitleaks_runner.is_excluded(file_path) is True:
            statuses.append(
                AnalyzerRunStatus(
                    analyzer="Gitleaks",
                    status="SKIPPED",
                    reason="Excluded path",
                    files_scanned=0,
                    duration_ms=0,
                )
            )
        else:
            gitleaks_name = (
                "GitleaksCLI" if self.gitleaks_runner.is_available() is True else "GitleaksBuiltin"
            )
            step_cands, step_status = self._run_discovery_step(
                gitleaks_name,
                lambda: self._discover_secret_candidates(code_content, file_path),
                line_offset=line_offset,
            )
            candidates.extend(step_cands)
            statuses.append(step_status)

        # 7. Insecure Configuration & Secret Checks
        step_cands, step_status = self._run_discovery_step(
            "ConfigSecurityScanner",
            lambda: self._discover_config_candidates(code_content, file_path),
            line_offset=line_offset,
        )
        candidates.extend(step_cands)
        statuses.append(step_status)

        # 8. Change-risk and Regression Heuristics (for "change" or "deep" modes)
        if scan_mode in ("change", "deep") or changed_files:
            step_cands, step_status = self._run_discovery_step(
                "ChangeRiskAnalyzer",
                lambda: self._discover_change_risk_candidates(
                    code_content=code_content,
                    file_path=file_path,
                    changed_files=changed_files or [],
                ),
                line_offset=line_offset,
            )
            candidates.extend(step_cands)
            statuses.append(step_status)
        else:
            statuses.append(
                AnalyzerRunStatus(
                    analyzer="ChangeRiskAnalyzer",
                    status="SKIPPED",
                    reason=f"Not enabled for scan_mode='{scan_mode}'",
                    files_scanned=0,
                    duration_ms=0,
                )
            )

        deduped = self._deduplicate_candidates(candidates)
        self.last_analyzer_statuses = statuses
        return deduped, statuses

    def discover_candidates(
        self,
        *,
        file_path: str,
        code_content: str,
        language: str = "python",
        scan_mode: str = "standard",  # "quick" | "standard" | "deep" | "change"
        changed_files: Sequence[str] | None = None,
        repository_id: UUID | None = None,
        workspace_root: str | None = None,
        line_offset: int = 1,
    ) -> list[BugCandidate]:
        """Run multi-detector discovery and normalize candidates."""
        candidates, _ = self.discover_candidates_with_status(
            file_path=file_path,
            code_content=code_content,
            language=language,
            scan_mode=scan_mode,
            changed_files=changed_files,
            repository_id=repository_id,
            workspace_root=workspace_root,
            line_offset=line_offset,
        )
        return candidates

    _DEPENDENCY_MANIFESTS = frozenset(
        {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "requirements.txt", "poetry.lock",
         "pipfile.lock", "go.sum", "cargo.lock", "gemfile.lock", "composer.lock", "pom.xml"}
    )
    _MULTILANG_LANGUAGES = frozenset({"javascript", "typescript", "js", "ts", "go", "golang", "java"})

    def _is_multilang_applicable(self, file_path: str, language: str | None = None) -> bool:
        """Return True when MultiLangSecurityScanner rules apply to this file/language."""
        if self.multilang_scanner.is_excluded_path(file_path) is True:
            return False
        effective_lang = (language or "").strip().lower()
        if not effective_lang or effective_lang == "unknown":
            detected = self.multilang_scanner.detect_language(file_path)
            effective_lang = detected.lower() if isinstance(detected, str) else "unknown"
        return effective_lang in self._MULTILANG_LANGUAGES

    def analyzers_run(
        self,
        file_path: str,
        *,
        language: str | None = None,
        scan_mode: str = "standard",
        changed_files: Sequence[str] | None = None,
    ) -> list[str]:
        """Return the exact deterministic analyzers executed by ``discover_candidates``.

        External CLI engines (``Semgrep``, ``GitleaksCLI``, ``OSVScanner``) are reported
        only when their underlying binary is actually available at runtime; otherwise
        built-in equivalents (or nothing for Semgrep) are reported honestly.
        """
        executed: list[str] = [
            "StaticBugScanner",
            "TaintAnalyzer",
        ]
        if self._is_multilang_applicable(file_path, language):
            executed.append("MultiLangSecurityScanner")
        if self.semgrep_runner.is_available() is True:
            executed.append("Semgrep")
        if self.gitleaks_runner.is_excluded(file_path) is not True:
            executed.append(
                "GitleaksCLI" if self.gitleaks_runner.is_available() is True else "GitleaksBuiltin"
            )
        if Path(file_path).name.lower() in self._DEPENDENCY_MANIFESTS:
            executed.append(
                "OSVScanner" if self.osv_runner.is_available() is True else "OSVBuiltin"
            )
        executed.append("ConfigSecurityScanner")
        if scan_mode in ("change", "deep") or bool(changed_files):
            executed.append("ChangeRiskAnalyzer")
        return list(dict.fromkeys(executed))

    def discover_candidates_with_metadata(
        self,
        *,
        file_path: str,
        code_content: str,
        language: str = "python",
        scan_mode: str = "standard",
        changed_files: Sequence[str] | None = None,
        repository_id: UUID | None = None,
        workspace_root: str | None = None,
        line_offset: int = 1,
    ) -> dict[str, Any]:
        """Run ``discover_candidates_with_status`` and return candidates alongside accurate analyzer metadata."""
        if not code_content or not code_content.strip():
            return {
                "candidates": [],
                "analyzers_run": [],
                "scanner_notes": [],
            }
        candidates, statuses = self.discover_candidates_with_status(
            file_path=file_path,
            code_content=code_content,
            language=language,
            scan_mode=scan_mode,
            changed_files=changed_files,
            repository_id=repository_id,
            workspace_root=workspace_root,
            line_offset=line_offset,
        )
        return {
            "candidates": candidates,
            "analyzers_run": self.analyzers_run(
                file_path,
                language=language,
                scan_mode=scan_mode,
                changed_files=changed_files,
            ),
            "analyzer_statuses": statuses,
            "scanner_notes": [
                *self.scanner_availability_notes(file_path),
                *self.last_discovery_failures,
            ],
            "discovery_failures": list(self.last_discovery_failures),
        }

    def scanner_availability_notes(self, file_path: str) -> list[str]:
        """Explains which optional external scanners did not run for this scan.

        Semgrep, Gitleaks and OSV-Scanner are optional binaries. Without this,
        a clean result could not be told apart from "the scanner wasn't there".
        """
        notes: list[str] = []
        if self.semgrep_runner.is_available() is not True:
            notes.append("Semgrep CLI is not installed on this server; Semgrep security rules did not run.")
        if self.gitleaks_runner.is_available() is not True and self.gitleaks_runner.is_excluded(file_path) is not True:
            notes.append("Gitleaks CLI is not installed; secrets were checked with built-in patterns only.")
        if Path(file_path).name.lower() in self._DEPENDENCY_MANIFESTS and self.osv_runner.is_available() is not True:
            notes.append("OSV-Scanner CLI is not installed; dependency vulnerabilities were checked against the built-in advisory list only.")
        return notes

    def _discover_ast_candidates(self, code: str, file_path: str) -> list[BugCandidate]:
        """Extract and normalize candidates from AST rule scanner."""
        scan_res = self.static_scanner.scan_code(content=code, file_path=file_path)
        findings = scan_res.get("findings", [])
        if (
            not findings
            and scan_res.get("has_syntax_errors")
            and file_path.endswith(".py")
            and textwrap.dedent(code) != code
        ):
            scan_res = self.static_scanner.scan_code(content=textwrap.dedent(code), file_path=file_path)
            findings = scan_res.get("findings", [])
        candidates: list[BugCandidate] = []

        for i, f in enumerate(findings):
            # StaticBugScanner nests category/end_line/evidence/remediation/
            # confidence under "metadata"; reading only top-level keys made every
            # AST finding "logic_error" with no end line, code evidence or
            # confidence. Prefer top-level, fall back to metadata.
            meta = f.get("metadata") or {}

            def pick(key: str, default: Any = None) -> Any:
                value = f.get(key)
                return value if value not in (None, "") else meta.get(key, default)

            rule_id = f.get("rule_id", f"AST-RULE-{i+1}")
            category = pick("category", "logic_error")
            severity = (f.get("severity") or "MEDIUM").upper()
            start_l = f.get("line_number") or f.get("line") or 1
            end_l = pick("end_line") or start_l

            reg_rule = self.rule_registry.get(rule_id)
            remediation = pick("remediation") or (reg_rule.remediation_template if reg_rule else "")
            message = f.get("message") or f.get("title", "")
            code_evidence = pick("evidence")
            evidence = str(code_evidence).strip() if code_evidence else message
            confidence = pick("confidence") or ("high" if pick("is_structural", True) else "medium")

            candidates.append(
                BugCandidate(
                    candidate_id=f"cand-ast-{i+1}-{start_l}",
                    rule_id=rule_id,
                    file_path=file_path,
                    start_line=start_l,
                    end_line=end_l,
                    category=category,
                    severity=severity,
                    evidence=evidence,
                    source_type="STATIC",
                    confidence=confidence,
                    remediation=remediation,
                    metadata={
                        "enclosing_symbol": pick("enclosing_symbol"),
                        "message": message,
                    },
                )
            )
        return candidates

    def _discover_taint_candidates(
        self,
        code: str,
        file_path: str,
        language: str,
    ) -> list[BugCandidate]:
        """Extract and normalize candidates from Taint Analyzer."""
        taint_results = self.taint_analyzer.analyze_source(code, file_path=file_path, language=language)
        if not taint_results and textwrap.dedent(code) != code:
            dedented = textwrap.dedent(code)
            taint_results = self.taint_analyzer.analyze_source(dedented, file_path=file_path, language=language)
        candidates: list[BugCandidate] = []

        for i, t in enumerate(taint_results):
            # Only include high-confidence unsanitized flows as primary candidates
            # (sanitized flows are kept if severity is medium or higher)
            if t.is_sanitized and t.severity == "LOW":
                continue

            candidates.append(
                BugCandidate(
                    candidate_id=f"cand-taint-{i+1}-{t.start_line}",
                    rule_id=t.rule_id,
                    file_path=file_path,
                    start_line=t.start_line,
                    end_line=t.end_line,
                    category=t.category,
                    severity=t.severity,
                    evidence=t.evidence,
                    source_type="TAINT",
                    confidence=t.confidence,
                    remediation=t.remediation,
                    metadata={
                        "source": t.source.to_dict(),
                        "sink": t.sink.to_dict(),
                        "vulnerability_type": t.vulnerability_type,
                        "sanitizers_found": [s.name for s in t.sanitizers_found],
                    },
                )
            )
        return candidates

    def _discover_multilang_candidates(
        self,
        code: str,
        file_path: str,
        language: str,
    ) -> list[BugCandidate]:
        """Extract security defect candidates using multi-language deterministic rules."""
        ml_findings = self.multilang_scanner.scan_code(code, file_path=file_path, language=language)
        candidates: list[BugCandidate] = []
        for f in ml_findings:
            cand_dict = f.to_candidate_dict()
            candidates.append(
                BugCandidate(
                    candidate_id=cand_dict["candidate_id"],
                    rule_id=cand_dict["rule_id"],
                    file_path=cand_dict["file_path"],
                    start_line=cand_dict["start_line"],
                    end_line=cand_dict["end_line"],
                    category=cand_dict["category"],
                    severity=cand_dict["severity"],
                    evidence=cand_dict["evidence"],
                    source_type=cand_dict["source_type"],
                    confidence=cand_dict["confidence"],
                    remediation=cand_dict["remediation"],
                    metadata=cand_dict["metadata"],
                )
            )
        return candidates

    def _discover_semgrep_candidates(
        self,
        code: str,
        file_path: str,
        workspace_root: str | None = None,
    ) -> list[BugCandidate]:
        """Extract candidates using Semgrep CE engine when available."""
        if not self.semgrep_runner.is_available():
            return []

        suffix = Path(file_path).suffix or ".txt"
        base_name = Path(file_path).name or f"scan_target{suffix}"

        candidates: list[BugCandidate] = []
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_file = Path(tmp_dir) / base_name
            tmp_file.write_text(code, encoding="utf-8")

            res = self.semgrep_runner.scan_path(target_path=tmp_file, workspace_root=tmp_dir)
            if not res.success:
                err_msg = getattr(res, "error_message", None) or "Semgrep returned unsuccessful status"
                raise RuntimeError(err_msg)

            for f in res.findings:
                cand_dict = f.to_candidate_dict()
                candidates.append(
                    BugCandidate(
                        candidate_id=cand_dict["candidate_id"],
                        rule_id=cand_dict["rule_id"],
                        file_path=file_path,
                        start_line=cand_dict["start_line"],
                        end_line=cand_dict["end_line"],
                        category=cand_dict["category"],
                        severity=cand_dict["severity"],
                        evidence=cand_dict["evidence"],
                        source_type=cand_dict["source_type"],
                        confidence=cand_dict["confidence"],
                        remediation=cand_dict["remediation"],
                        metadata=cand_dict["metadata"],
                    )
                )

        return candidates

    def _discover_osv_candidates(self, code: str, file_path: str) -> list[BugCandidate]:
        """Extract supply-chain vulnerability candidates from lockfile content."""
        osv_findings = self.osv_runner.scan_lockfile_content(file_path=file_path, content=code)
        candidates: list[BugCandidate] = []
        for f in osv_findings:
            cand_dict = f.to_candidate_dict()
            candidates.append(
                BugCandidate(
                    candidate_id=cand_dict["candidate_id"],
                    rule_id=cand_dict["rule_id"],
                    file_path=cand_dict["file_path"],
                    start_line=cand_dict["start_line"],
                    end_line=cand_dict["end_line"],
                    category=cand_dict["category"],
                    severity=cand_dict["severity"],
                    evidence=cand_dict["evidence"],
                    source_type=cand_dict["source_type"],
                    confidence=cand_dict["confidence"],
                    remediation=cand_dict["remediation"],
                    metadata=cand_dict["metadata"],
                )
            )
        return candidates

    def _discover_secret_candidates(self, code: str, file_path: str) -> list[BugCandidate]:
        """Extract hardcoded secrets using Gitleaks scanner with strict value redaction."""
        secret_findings = self.gitleaks_runner.scan_text(content=code, file_path=file_path)
        candidates: list[BugCandidate] = []
        for f in secret_findings:
            cand_dict = f.to_candidate_dict()
            candidates.append(
                BugCandidate(
                    candidate_id=cand_dict["candidate_id"],
                    rule_id=cand_dict["rule_id"],
                    file_path=cand_dict["file_path"],
                    start_line=cand_dict["start_line"],
                    end_line=cand_dict["end_line"],
                    category=cand_dict["category"],
                    severity=cand_dict["severity"],
                    evidence=cand_dict["evidence"],
                    source_type=cand_dict["source_type"],
                    confidence=cand_dict["confidence"],
                    remediation=cand_dict["remediation"],
                    metadata=cand_dict["metadata"],
                )
            )
        return candidates

    def _discover_config_candidates(self, code: str, file_path: str) -> list[BugCandidate]:
        """Detect common insecure configuration patterns in configs/routers."""
        candidates: list[BugCandidate] = []
        lines = code.splitlines()

        debug_pattern = re.compile(r'^\s*(?:DEBUG|debug)\s*=\s*True\b')
        cors_pattern = re.compile(r'allow_origins\s*=\s*\[\s*["\']\*["\']\s*\]')

        for i, line in enumerate(lines, start=1):
            if debug_pattern.search(line):
                candidates.append(
                    BugCandidate(
                        candidate_id=f"cand-cfg-debug-{i}",
                        rule_id="CFG-DEBUG-001",
                        file_path=file_path,
                        start_line=i,
                        end_line=i,
                        category="configuration",
                        severity="HIGH",
                        evidence="Application has `debug=True` hardcoded.",
                        source_type="CONFIG",
                        confidence="high",
                        remediation="Drive debug flag via environment variable, defaulting to False in production.",
                    )
                )
            if cors_pattern.search(line):
                candidates.append(
                    BugCandidate(
                        candidate_id=f"cand-cfg-cors-{i}",
                        rule_id="CFG-CORS-001",
                        file_path=file_path,
                        start_line=i,
                        end_line=i,
                        category="security",
                        severity="MEDIUM",
                        evidence="Wildcard CORS origins `allow_origins=['*']` detected.",
                        source_type="CONFIG",
                        confidence="medium",
                        remediation="Restrict CORS allowed origins to specific trusted domains.",
                    )
                )

        return candidates

    def _discover_change_risk_candidates(
        self,
        code_content: str,
        file_path: str,
        changed_files: Sequence[str],
    ) -> list[BugCandidate]:
        """Analyze change risk heuristics on modified files."""
        candidates: list[BugCandidate] = []
        lines = code_content.splitlines()

        # Check for modified critical signatures or breaking interface alterations
        todo_fixme_pattern = re.compile(r'#\s*(?:TODO|FIXME|BUG|HACK):\s*(.+)', re.IGNORECASE)

        for i, line in enumerate(lines, start=1):
            match = todo_fixme_pattern.search(line)
            if match:
                comment = match.group(1).strip()
                if any(w in comment.lower() for w in ("bug", "broken", "temporary", "fixme", "crash")):
                    candidates.append(
                        BugCandidate(
                            candidate_id=f"cand-change-risk-{i}",
                            rule_id="RISK-UNRESOLVED-001",
                            file_path=file_path,
                            start_line=i,
                            end_line=i,
                            category="logic_error",
                            severity="LOW",
                            evidence=f"Unresolved defect comment ({match.group(0).strip()}): '{comment}'",
                            source_type="CHANGE_RISK",
                            confidence="medium",
                            remediation="Resolve and verify fix before committing changes.",
                        )
                    )

        return candidates

    def _deduplicate_candidates(self, candidates: list[BugCandidate]) -> list[BugCandidate]:
        """Deduplicate candidates on (file_path, start_line, category, rule_id) keeping highest severity."""
        severity_rank = {"CRITICAL": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1, "INFO": 0}
        seen: dict[tuple[str, int, str, str], BugCandidate] = {}

        for cand in candidates:
            # Group by file_path, start_line, category, and normalized rule_id to avoid clobbering distinct checks
            key = (cand.file_path, cand.start_line, cand.category, cand.rule_id)
            if key not in seen:
                seen[key] = cand
            else:
                existing = seen[key]
                if severity_rank.get(cand.severity, 0) > severity_rank.get(existing.severity, 0):
                    seen[key] = cand

        return list(seen.values())
