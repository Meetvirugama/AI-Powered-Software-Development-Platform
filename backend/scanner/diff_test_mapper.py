"""backend/scanner/diff_test_mapper.py

Diff-to-Test Mapping Engine for Autonomous Diff-Based Verification.
Part of Phase 4 (task.md §6 & §17 / TASK_PLANNER_IMPLEMENTATION_PLAN.md Phase 4).

Maps modified files and symbol call edges to specific existing test suites (pytest & vitest),
enforcing a 120s execution ceiling and structured multi-level evidence confidence.
"""

from __future__ import annotations

import ast
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_TEST_TIMEOUT_SECONDS = 120


@dataclass(frozen=True)
class TestCommandPlan:
    """Executable single-framework test run derived from diff mapping."""

    framework: str  # "pytest", "vitest", "jest", "unittest"
    command: str
    arguments: list[str]
    test_files: list[str]
    timeout_seconds: int = DEFAULT_TEST_TIMEOUT_SECONDS

    def to_cli_string(self) -> str:
        return " ".join([self.command, *self.arguments]).strip()


@dataclass
class TestMappingEvidence:
    """Evidence record supporting why a test was selected for a modified file."""

    source_file: str
    test_file: str
    confidence: str  # "PROVEN", "STRONG", "SUSPECTED"
    evidence_type: str  # "direct_import", "exact_name_match", "stem_match", "directory_match"
    reason: str


@dataclass
class DiffTestMappingResult:
    """Outcome of mapping changed repository files to targeted test suites."""

    changed_files: list[str]
    mapped_tests: list[str]
    test_framework: str  # "pytest", "vitest", "mixed", "none"
    test_command: str
    timeout_seconds: int = DEFAULT_TEST_TIMEOUT_SECONDS
    evidence: list[TestMappingEvidence] = field(default_factory=list)
    command_plans: list[TestCommandPlan] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "changed_files": self.changed_files,
            "mapped_tests": self.mapped_tests,
            "test_framework": self.test_framework,
            "test_command": self.test_command,
            "timeout_seconds": self.timeout_seconds,
            "command_plans": [
                {
                    "framework": p.framework,
                    "command": p.command,
                    "arguments": p.arguments,
                    "test_files": p.test_files,
                    "timeout_seconds": p.timeout_seconds,
                }
                for p in self.command_plans
            ],
            "evidence": [
                {
                    "source_file": e.source_file,
                    "test_file": e.test_file,
                    "confidence": e.confidence,
                    "evidence_type": e.evidence_type,
                    "reason": e.reason,
                }
                for e in self.evidence
            ],
        }


class DiffTestMapper:
    """Discovers and maps modified files in a diff to existing unit and integration test files."""

    def __init__(self, workspace_root: Path | str) -> None:
        self.workspace_root = Path(workspace_root).resolve()

    def discover_workspace_tests(self) -> tuple[list[str], list[str]]:
        """Scan workspace and classify existing test files into (python_tests, frontend_tests)."""
        python_tests: list[str] = []
        frontend_tests: list[str] = []

        for parent, dirnames, filenames in os.walk(self.workspace_root):
            # Prune ignore folders
            dirnames[:] = [
                d
                for d in dirnames
                if not d.startswith(".")
                and d not in ("node_modules", ".venv", "__pycache__", "dist", "build")
            ]

            for fname in filenames:
                file_path = Path(parent) / fname
                try:
                    rel_posix = file_path.relative_to(self.workspace_root).as_posix()
                except ValueError:
                    continue

                # Python test detection
                if fname.startswith("test_") and fname.endswith(".py"):
                    python_tests.append(rel_posix)
                elif fname.endswith("_test.py"):
                    python_tests.append(rel_posix)
                # Frontend test detection
                elif fname.endswith((".test.tsx", ".test.ts", ".spec.tsx", ".spec.ts", ".test.jsx", ".test.js")):
                    frontend_tests.append(rel_posix)

        return sorted(python_tests), sorted(frontend_tests)

    @staticmethod
    def _python_test_imports_source(test_content: str, source_path: str) -> bool:
        """Check via Python AST whether test_content genuinely imports the changed module."""
        stem = PurePosixPath(source_path).stem
        mod_no_ext = PurePosixPath(source_path).with_suffix("").as_posix().replace("/", ".")
        mod_parent = PurePosixPath(source_path).parent.as_posix().replace("/", ".")
        try:
            tree = ast.parse(test_content)
        except SyntaxError:
            return f"import {stem}" in test_content or f"from {stem}" in test_content or f"{mod_no_ext}" in test_content

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == mod_no_ext or alias.name.endswith(f".{stem}") or alias.name == stem:
                        return True
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == mod_no_ext or mod.endswith(f".{stem}") or mod == stem:
                    return True
                if mod == mod_parent and any(a.name == stem for a in node.names):
                    return True
        return False

    def _detect_js_framework(self) -> str:
        from scanner.task_test_planner import TaskTestPlanner

        detected = TaskTestPlanner(self.workspace_root).detect_framework(repo_root=self.workspace_root)
        return detected if detected in ("vitest", "jest") else "vitest"

    def map_changed_files(self, changed_files: list[str]) -> DiffTestMappingResult:
        """Map modified repository files to relevant test suites with evidence."""
        clean_changed = [f.replace("\\", "/").lstrip("/") for f in changed_files if f.strip()]
        if not clean_changed:
            return DiffTestMappingResult(
                changed_files=[],
                mapped_tests=[],
                test_framework="none",
                test_command="",
            )

        py_tests, fe_tests = self.discover_workspace_tests()
        mapped_tests: list[str] = []
        evidence_list: list[TestMappingEvidence] = []

        has_py_changes = any(f.endswith(".py") for f in clean_changed)
        has_fe_changes = any(
            f.endswith((".ts", ".tsx", ".js", ".jsx", ".css", ".html")) for f in clean_changed
        )

        for changed in clean_changed:
            changed_path = Path(changed)
            stem = changed_path.stem
            if changed in py_tests or changed in fe_tests:
                if changed not in mapped_tests:
                    mapped_tests.append(changed)
                evidence_list.append(
                    TestMappingEvidence(
                        source_file=changed,
                        test_file=changed,
                        confidence="PROVEN",
                        evidence_type="direct_test_file",
                        reason="Modified file is itself an executable test file.",
                    )
                )
                continue

            if changed.endswith(".py"):
                for t in py_tests:
                    t_name = Path(t).name
                    if t_name == f"test_{stem}.py" or t_name == f"{stem}_test.py":
                        if t not in mapped_tests:
                            mapped_tests.append(t)
                        evidence_list.append(
                            TestMappingEvidence(
                                source_file=changed,
                                test_file=t,
                                confidence="STRONG",
                                evidence_type="exact_name_match",
                                reason=f"Test file '{t}' matches source stem '{stem}'.",
                            )
                        )
                    elif stem in t_name:
                        if t not in mapped_tests:
                            mapped_tests.append(t)
                        evidence_list.append(
                            TestMappingEvidence(
                                source_file=changed,
                                test_file=t,
                                confidence="STRONG",
                                evidence_type="stem_match",
                                reason=f"Test file '{t}' contains source stem '{stem}'.",
                            )
                        )
                    else:
                        test_full = self.workspace_root / t
                        if test_full.exists():
                            try:
                                content = test_full.read_text(encoding="utf-8", errors="ignore")
                                if self._python_test_imports_source(content, changed):
                                    if t not in mapped_tests:
                                        mapped_tests.append(t)
                                    evidence_list.append(
                                        TestMappingEvidence(
                                            source_file=changed,
                                            test_file=t,
                                            confidence="SUSPECTED",
                                            evidence_type="direct_import",
                                            reason=f"Test file '{t}' imports source module '{stem}'.",
                                        )
                                    )
                            except OSError as exc:
                                logger.debug("Skipping unreadable test file '%s' during import mapping: %s", t, exc)

            if changed_path.suffix in (".ts", ".tsx", ".js", ".jsx"):
                for t in fe_tests:
                    t_name = Path(t).name
                    if stem in t_name or changed_path.stem.lower() in t_name.lower():
                        if t not in mapped_tests:
                            mapped_tests.append(t)
                        evidence_list.append(
                            TestMappingEvidence(
                                source_file=changed,
                                test_file=t,
                                confidence="STRONG",
                                evidence_type="stem_match",
                                reason=f"Frontend test '{t}' matches component '{stem}'.",
                            )
                        )

        js_framework = self._detect_js_framework() if (has_fe_changes or any(t in fe_tests for t in mapped_tests)) else "vitest"
        if has_py_changes and has_fe_changes:
            framework = "mixed"
        elif has_py_changes:
            framework = "pytest"
        elif has_fe_changes:
            framework = js_framework
        else:
            framework = "pytest" if py_tests else "none"

        command_plans: list[TestCommandPlan] = []
        py_mapped = [t for t in mapped_tests if t in py_tests]
        fe_mapped = [t for t in mapped_tests if t in fe_tests]

        if py_mapped:
            command_plans.append(
                TestCommandPlan(
                    framework="pytest",
                    command="pytest",
                    arguments=py_mapped,
                    test_files=py_mapped,
                    timeout_seconds=DEFAULT_TEST_TIMEOUT_SECONDS,
                )
            )
        if fe_mapped:
            if js_framework == "jest":
                command_plans.append(
                    TestCommandPlan(
                        framework="jest",
                        command="npm",
                        arguments=["test", "--", *fe_mapped],
                        test_files=fe_mapped,
                        timeout_seconds=DEFAULT_TEST_TIMEOUT_SECONDS,
                    )
                )
            else:
                command_plans.append(
                    TestCommandPlan(
                        framework="vitest",
                        command="npx",
                        arguments=["vitest", "run", *fe_mapped],
                        test_files=fe_mapped,
                        timeout_seconds=DEFAULT_TEST_TIMEOUT_SECONDS,
                    )
                )

        if command_plans:
            command = " && ".join(p.to_cli_string() for p in command_plans)
        elif framework == "pytest":
            command = "pytest backend/tests/"
        elif framework in ("vitest", "jest"):
            command = "npm --prefix frontend test"
        else:
            command = ""

        return DiffTestMappingResult(
            changed_files=clean_changed,
            mapped_tests=mapped_tests,
            test_framework=framework,
            test_command=command,
            timeout_seconds=DEFAULT_TEST_TIMEOUT_SECONDS,
            evidence=evidence_list,
            command_plans=command_plans,
        )
