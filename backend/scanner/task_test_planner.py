"""Task Planning Test Discovery & Test Execution Plan Engine.

Owner: Prit Zania — Week 3 Day 2 Deliverable (Docs/week3.md §6 F32, F35 & Docs/daily_tasks.md line 614)
Reference: Docs/week3.md §6 (F32 Task Planner and Human Approval, F35 Restricted Test Runner)

Responsibilities:
1. Discover existing unit and integration test files for affected source files and symbols.
2. Inspect test call edges to identify specific test cases exercising modified symbols.
3. Detect untested symbols that lack test coverage across the repository.
4. Propose standardized new test file paths and test function names matching detected framework conventions.
5. Formulate the canonical test execution command line for the Day 4 Restricted Test Runner sandbox.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from uuid import UUID

logger = logging.getLogger(__name__)

from app.schemas.planner_context import (
    AffectedSymbol,
    ProposedTest,
    TestExecutionPlan,
)

from scanner.framework_detector import FrameworkDetector
from scanner.symbols import Symbol, SymbolEdge
from scanner.test_mapper import FileTestMapper


class TaskTestPlanner:
    """Plans test execution and proposes test coverage for task planning."""

    def __init__(self, repo_root: Path | str | None = None) -> None:
        """Initialize test planner with optional repository root directory."""
        self.repo_root = Path(repo_root) if repo_root else None
        self._framework_detector = FrameworkDetector()

    # -----------------------------------------------------------------------
    # 1. Framework Detection
    # -----------------------------------------------------------------------

    def detect_framework(
        self,
        repo_root: Path | str | None = None,
        file_paths: Sequence[str] | None = None,
    ) -> str:
        """Detect the dominant test framework (pytest, unittest, jest)."""
        target_root = Path(repo_root) if repo_root else self.repo_root

        # First check explicit file list if provided
        if file_paths:
            norm_paths = [p.replace("\\", "/").lower() for p in file_paths]
            if any("vitest.config" in p or "vitest" in p for p in norm_paths):
                return "vitest"
            if any(p.endswith((".test.ts", ".spec.ts", ".test.tsx", ".spec.tsx", ".test.js", ".spec.js")) for p in norm_paths):
                return "jest"
            if any("pytest" in p or "conftest.py" in p or "pytest.ini" in p for p in norm_paths):
                return "pytest"

        # Check directory manifests via FrameworkDetector
        if target_root and target_root.exists():
            vitest_configs = ("vitest.config.ts", "vitest.config.js", "vitest.config.mts", "vitest.config.mjs")
            if any((target_root / cfg).exists() for cfg in vitest_configs):
                return "vitest"
            pkg_json = target_root / "package.json"
            if pkg_json.exists():
                try:
                    pkg_text = pkg_json.read_text(encoding="utf-8", errors="ignore")
                    if '"vitest"' in pkg_text:
                        return "vitest"
                except Exception:
                    pass
            try:
                res = self._framework_detector.detect(repo_root=str(target_root))
                if res and res.framework:
                    fw_raw = getattr(res.framework, "value", res.framework)
                    fw_name = str(fw_raw).lower()
                    if "vitest" in fw_name:
                        return "vitest"
                    if "jest" in fw_name:
                        return "jest"
                    if "unittest" in fw_name:
                        return "unittest"
                    if "pytest" in fw_name:
                        return "pytest"
            except Exception as exc:
                logger.debug("Framework detector failed on workspace_root: %s", exc)

        # Try FrameworkDetector with file_list if available
        if file_paths:
            try:
                res = self._framework_detector.detect(file_list=file_paths)
                if res and res.framework:
                    fw_raw = getattr(res.framework, "value", res.framework)
                    fw_name = str(fw_raw).lower()
                    if "vitest" in fw_name:
                        return "vitest"
                    if "jest" in fw_name:
                        return "jest"
                    if "unittest" in fw_name:
                        return "unittest"
                    if "pytest" in fw_name:
                        return "pytest"
            except Exception as exc:
                logger.debug("Framework detector failed on file_paths: %s", exc)

        return "pytest"


    # -----------------------------------------------------------------------
    # 2. Existing Test Discovery
    # -----------------------------------------------------------------------

    def discover_existing_tests(
        self,
        affected_files: Sequence[str],
        repo_symbols: Sequence[Symbol],
        repo_edges: Sequence[SymbolEdge],
        file_paths: Mapping[UUID, str],
    ) -> tuple[list[str], list[str]]:
        """Identify test files and specific test functions covering affected files.

        Returns:
            Tuple of (existing_test_files, existing_test_cases).
        """
        norm_paths = {fid: p.replace("\\", "/").lstrip("/") for fid, p in file_paths.items()}
        test_mapper = FileTestMapper(list(repo_symbols), list(repo_edges), dict(file_paths))

        # Build reverse map: source_file -> set(test_files)
        test_to_source = test_mapper.map_tests()
        source_to_tests: dict[str, set[str]] = {}
        for t_file, s_file in test_to_source.items():
            norm_s = s_file.replace("\\", "/").lstrip("/")
            norm_t = t_file.replace("\\", "/").lstrip("/")
            source_to_tests.setdefault(norm_s, set()).add(norm_t)

        matched_test_files: set[str] = set()
        for aff in affected_files:
            aff_norm = aff.replace("\\", "/").lstrip("/")
            if aff_norm in source_to_tests:
                matched_test_files.update(source_to_tests[aff_norm])

            # Also check conventional naming matches
            aff_base = os.path.basename(aff_norm)
            aff_stem = os.path.splitext(aff_base)[0]

            for fid, p in norm_paths.items():
                if test_mapper.is_test_file(fid):
                    p_lower = p.lower()
                    if aff_stem.lower() in p_lower:
                        matched_test_files.add(p)

        # Discover individual test cases from symbols
        existing_test_cases: set[str] = set()
        test_file_paths_set = set(matched_test_files)

        for sym in repo_symbols:
            f_path = norm_paths.get(sym.file_id, "")
            if f_path in test_file_paths_set:
                s_name = sym.name.lower()
                if s_name.startswith("test"):
                    existing_test_cases.add(sym.name)

        return sorted(matched_test_files), sorted(existing_test_cases)

    # -----------------------------------------------------------------------
    # 3. Missing Coverage & New Test Proposals
    # -----------------------------------------------------------------------

    def propose_new_tests(
        self,
        directly_modified: Sequence[AffectedSymbol],
        existing_test_cases: Sequence[str],
        framework: str,
        *,
        symbol_edges: Sequence[SymbolEdge] | None = None,
        file_test_mapper: FileTestMapper | None = None,
    ) -> tuple[list[str], list[ProposedTest]]:
        """Identify uncovered modified symbols and propose new test files/names.

        Uses evidence hierarchy (task.md §8):
        1. Test call edges linking test functions directly to the symbol.
        2. File-to-test mapping associations.
        3. Name-based case matching fallback.

        Returns:
            Tuple of (untested_symbols, proposed_tests).
        """
        existing_cases_lower = {c.lower() for c in existing_test_cases}
        untested_symbols: list[str] = []
        proposed_tests: list[ProposedTest] = []
        seen_proposals: set[str] = set()

        edges = list(symbol_edges or [])
        test_callers_for_symbol: dict[str, list[str]] = {}
        for edge in edges:
            # Support both legacy caller/callee attributes and canonical SymbolEdge source_id/target_id.
            caller = getattr(edge, "caller_symbol", None) or getattr(edge, "source_id", "")
            callee = getattr(edge, "callee_symbol", None) or getattr(edge, "target_id", "")
            if caller and callee and "test" in str(caller).lower():
                test_callers_for_symbol.setdefault(str(callee), []).append(str(caller))

        for sym in directly_modified:
            sym_clean = sym.name.lower().lstrip("_")

            # Evidence 1: Test call edge directly exercising symbol
            has_test_edge = bool(test_callers_for_symbol.get(sym.name))

            # Evidence 2: File test mapping
            has_file_test = False
            if file_test_mapper and sym.file_path:
                try:
                    mapped = file_test_mapper.find_tests_for_file(sym.file_path)
                    has_file_test = bool(mapped)
                except Exception as exc:
                    logger.debug("File test mapper failed on %s: %s", sym.file_path, exc)

            # Evidence 3: Heuristic name matching
            has_name_match = bool(sym_clean) and any(sym_clean in tc for tc in existing_cases_lower)

            covered = has_test_edge or has_file_test or has_name_match

            if not covered:
                untested_symbols.append(sym.name)

                # Formulate target test path
                src_path = sym.file_path.replace("\\", "/").lstrip("/")
                src_dir = os.path.dirname(src_path)
                src_base = os.path.basename(src_path)
                src_stem, src_ext = os.path.splitext(src_base)

                if src_ext.lower() in (".ts", ".tsx", ".js", ".jsx"):
                    if src_dir:
                        suggested_file = f"{src_dir}/__tests__/{src_stem}.test{src_ext}"
                    else:
                        suggested_file = f"tests/{src_stem}.test{src_ext}"
                    suggested_name = f"test_{sym.name}_expected_behavior"
                else:
                    # Python pytest / unittest
                    if src_dir.startswith("src/"):
                        test_dir = "tests/" + src_dir[4:]
                    elif src_dir:
                        test_dir = f"tests/{src_dir}"
                    else:
                        test_dir = "tests"
                    suggested_file = f"{test_dir}/test_{src_stem}.py".replace("//", "/")
                    suggested_name = f"test_{sym.name}_success"

                prop_key = f"{suggested_file}::{suggested_name}"
                if prop_key not in seen_proposals:
                    seen_proposals.add(prop_key)
                    proposed_tests.append(
                        ProposedTest(
                            target_symbol=sym.name,
                            target_file=sym.file_path,
                            suggested_test_file=suggested_file,
                            suggested_test_name=suggested_name,
                            framework=framework,
                        )
                    )

        return untested_symbols, proposed_tests

    # -----------------------------------------------------------------------
    # 4. Command Line Generation & Batching
    # -----------------------------------------------------------------------

    def build_test_command(
        self,
        framework: str,
        existing_test_files: Sequence[str],
        proposed_new_test_files: Sequence[str] | None = None,
        *,
        max_files: int | None = None,
    ) -> str:
        """Format the exact test CLI command for the Restricted Test Runner sandbox.

        Avoids arbitrary silent truncation unless max_files is explicitly requested.
        """
        all_test_files = list(existing_test_files)
        if not all_test_files and proposed_new_test_files:
            all_test_files = list(proposed_new_test_files)

        selected_files = all_test_files if max_files is None else all_test_files[:max_files]

        if framework == "pytest":
            if selected_files:
                files_str = " ".join(selected_files)
                return f"pytest {files_str} -v --tb=short"
            return "pytest tests/ -v --tb=short"

        elif framework == "unittest":
            if selected_files:
                files_str = " ".join(selected_files)
                return f"python -m unittest {files_str}"
            return "python -m unittest discover tests/"

        elif framework == "jest":
            if selected_files:
                files_str = " ".join(selected_files)
                return f"npm test -- {files_str} --verbose"
            return "npm test -- --verbose"

        elif framework == "vitest":
            if selected_files:
                files_str = " ".join(selected_files)
                return f"npx vitest run {files_str}"
            return "npx vitest run"

        return "pytest tests/ -v"

    def build_test_manifest_batches(
        self,
        test_files: Sequence[str],
        batch_size: int = 15,
    ) -> list[list[str]]:
        """Partition large test suites into bounded batches to avoid command line overflow."""
        file_list = list(test_files)
        if not file_list:
            return []
        return [file_list[i : i + batch_size] for i in range(0, len(file_list), batch_size)]

    # -----------------------------------------------------------------------
    # 5. End-to-End Test Plan Generation
    # -----------------------------------------------------------------------

    def create_test_plan(
        self,
        affected_files: Sequence[str],
        directly_modified: Sequence[AffectedSymbol],
        repo_symbols: Sequence[Symbol],
        repo_edges: Sequence[SymbolEdge],
        file_paths: Mapping[UUID, str],
        repo_root: Path | str | None = None,
    ) -> TestExecutionPlan:
        """Build canonical TestExecutionPlan connecting blast radius to test execution."""
        js_exts = (".ts", ".tsx", ".js", ".jsx")
        affected_is_js = any(a.lower().endswith(js_exts) for a in affected_files)
        scoped_paths = [
            p for p in file_paths.values()
            if p.lower().endswith(js_exts) == affected_is_js
        ] if affected_files else list(file_paths.values())
        framework = self.detect_framework(repo_root=repo_root, file_paths=scoped_paths)
        existing_files, existing_cases = self.discover_existing_tests(
            affected_files=affected_files,
            repo_symbols=repo_symbols,
            repo_edges=repo_edges,
            file_paths=file_paths,
        )

        untested_syms, proposed = self.propose_new_tests(
            directly_modified=directly_modified,
            existing_test_cases=existing_cases,
            framework=framework,
        )

        cmd = self.build_test_command(
            framework=framework,
            existing_test_files=existing_files,
            proposed_new_test_files=[p.suggested_test_file for p in proposed],
        )

        return TestExecutionPlan(
            framework=framework,
            existing_test_files=existing_files,
            existing_test_cases=existing_cases,
            untested_symbols=untested_syms,
            proposed_new_tests=proposed,
            recommended_test_command=cmd,
            test_budget_timeout_seconds=60,
        )
