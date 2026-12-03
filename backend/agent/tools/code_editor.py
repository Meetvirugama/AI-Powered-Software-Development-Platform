"""backend/agent/tools/code_editor.py

Autonomous Code Modification Engine & AST-Aware Patching.
Part of Phase 3 (Autonomous Code Modification Engine / task.md Parts 5 & 17).

Provides:
- AST-Aware file patching with atomic pre-validation (Python, JSON, TypeScript/JavaScript)
- Safe file deletion validator with inbound dependency, CI workflow, and test verification
- Unified diff hunk parsing and application
"""

from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path, PurePosixPath
import re
from typing import Any

import yaml

from app.core.secret_redaction import redact
from sandbox.path_guard import WorkspacePathGuard
from scanner.detector import LanguageDetector
from scanner.parser import Parser
from scanner.symbols import FileInfo

logger = logging.getLogger(__name__)

_LANGUAGE_DETECTOR = LanguageDetector()
_CODE_PARSER = Parser()
_JS_TS_IMPORT_RE = re.compile(
    r"""(?:import|export)\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]"""
    r"""|(?:require|import)\s*\(\s*['"]([^'"]+)['"]\s*\)"""
    r"""|(?:jest|vi)\.mock\s*\(\s*['"]([^'"]+)['"]"""
)
_DIFF_HUNK_HEADER_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")


def _find_first_error_point(node: Any) -> tuple[int, int] | None:
    """Locate the first (1-indexed line, 1-indexed col) AST error inside a Tree-sitter node."""
    stack = [node]
    while stack:
        curr = stack.pop(0)
        if getattr(curr, "is_error", False) or getattr(curr, "is_missing", False) or getattr(curr, "type", "") == "ERROR":
            pt = getattr(curr, "start_point", None)
            if isinstance(pt, (tuple, list)) and len(pt) >= 2:
                return int(pt[0]) + 1, int(pt[1]) + 1
            return None
        children = getattr(curr, "children", None) or []
        if children:
            stack = list(children) + stack
    return None


def validate_syntax_content(file_path: str, content: str) -> tuple[bool, str | None]:
    """Validate source syntax across Python, JSON, YAML, and Tree-sitter-supported languages."""
    ext = Path(file_path).suffix.lower()

    if ext in (".py", ".pyi"):
        try:
            ast.parse(content, filename=file_path)
            return True, None
        except SyntaxError as syn_err:
            return False, f"Python syntax error in '{file_path}' (Python SyntaxError at line {syn_err.lineno}): {syn_err.msg}"
        except Exception as exc:
            return False, f"Python syntax error in '{file_path}': {exc}"

    if ext == ".json":
        try:
            json.loads(content)
            return True, None
        except json.JSONDecodeError as json_err:
            return False, f"JSON syntax error in '{file_path}' (JSON decode error at line {json_err.lineno}, col {json_err.colno}): {json_err.msg}"

    if ext in (".yml", ".yaml"):
        try:
            list(yaml.safe_load_all(content))
            return True, None
        except yaml.YAMLError as yaml_err:
            return False, f"YAML syntax error in '{file_path}': {yaml_err}"

    detected_lang = _LANGUAGE_DETECTOR.detect(file_path)
    if detected_lang != "unknown" and _CODE_PARSER.is_language_supported(detected_lang):
        f_info = FileInfo(
            path=file_path,
            size_bytes=len(content.encode("utf-8", errors="replace")),
            language=detected_lang,
            is_binary=False,
        )
        parse_res = _CODE_PARSER.parse_with_status(f_info, content)
        if parse_res.has_syntax_errors:
            loc = _find_first_error_point(parse_res.tree.root_node) if getattr(parse_res.tree, "root_node", None) else None
            loc_str = f" at line {loc[0]}, col {loc[1]}" if loc else ""
            return (
                False,
                f"{detected_lang} syntax/delimiter error in '{file_path}'{loc_str} ({parse_res.grammar_backend or 'parser'}).",
            )
        return True, None

    return True, None


@dataclass
class PatchResult:
    """Outcome of an AST-aware patch application."""

    success: bool
    file_path: str
    occurrences_replaced: int = 0
    error: str | None = None
    ast_valid: bool = True
    syntax_error_details: str | None = None


@dataclass
class SafeDeletionCheckResult:
    """Verification outcome certifying whether a file can be safely deleted."""

    can_delete: bool
    file_path: str
    blocking_reason: str | None = None
    inbound_import_references: list[str] = None
    ci_workflow_references: list[str] = None
    test_references: list[str] = None

    def __post_init__(self) -> None:
        if self.inbound_import_references is None:
            self.inbound_import_references = []
        if self.ci_workflow_references is None:
            self.ci_workflow_references = []
        if self.test_references is None:
            self.test_references = []


class SafeFileDeletionValidator:
    """Enforces non-negotiable safe file deletion rules (task.md §5 / Phase 3).

    Prohibits file deletion unless:
    1. It is not a root project manifest or protected infrastructure file.
    2. Dependency graphs confirm 0 inbound imports across the repository.
    3. 0 CI/CD workflow references exist in .github/workflows.
    4. 0 test references exist in test files.
    """

    PROTECTED_MANIFESTS: frozenset[str] = frozenset(
        {
            "package.json",
            "package-lock.json",
            "pyproject.toml",
            "requirements.txt",
            "requirements-dev.txt",
            "setup.py",
            "setup.cfg",
            "alembic.ini",
            "dockerfile",
            "docker-compose.yml",
            "docker-compose.yaml",
            "tsconfig.json",
            "vite.config.ts",
            "vitest.config.ts",
            "jest.config.js",
            "pytest.ini",
            ".gitignore",
            ".gitleaks.toml",
        }
    )

    @classmethod
    def _python_imports_target(
        cls,
        *,
        curr_file: Path,
        curr_dir_rel: str,
        target_rel_posix: str,
        target_module: str,
        target_stem: str,
        content: str,
    ) -> bool:
        """Check whether a Python source or test file genuinely imports or path-references the target."""
        if target_rel_posix in content:
            return True
        target_parent_mod = PurePosixPath(target_rel_posix).parent.as_posix().replace("/", ".")
        if target_parent_mod == ".":
            target_parent_mod = ""
        curr_pkg = curr_dir_rel.replace("/", ".") if curr_dir_rel != "." else ""

        try:
            tree = ast.parse(content, filename=str(curr_file))
        except SyntaxError:
            import_patterns = [
                rf"(?:^|\n)\s*import\s+[^\n]*\b{re.escape(target_module)}\b",
                rf"(?:^|\n)\s*from\s+{re.escape(target_module)}\s+import\b",
            ]
            if not target_parent_mod:
                import_patterns.append(rf"(?:^|\n)\s*(?:import|from)\s+{re.escape(target_stem)}\b")
            return any(re.search(pat, content) for pat in import_patterns)

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported = alias.name.lower()
                    if imported == target_module or (not target_parent_mod and imported == target_stem):
                        return True
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").lower()
                if node.level > 0 and curr_pkg:
                    parts = curr_pkg.split(".")
                    up = node.level - 1
                    base_pkg = ".".join(parts[: len(parts) - up]) if up < len(parts) else ""
                    resolved_mod = f"{base_pkg}.{mod}".strip(".") if mod else base_pkg
                elif node.level > 0:
                    resolved_mod = mod
                else:
                    resolved_mod = mod

                if resolved_mod == target_module:
                    return True
                if not mod and node.level > 0:
                    base_cmp = curr_pkg if node.level == 1 else ""
                    if base_cmp == target_parent_mod and any(a.name.lower() == target_stem for a in node.names):
                        return True
                if resolved_mod == target_parent_mod and any(a.name.lower() == target_stem for a in node.names):
                    return True
                if not target_parent_mod and resolved_mod == target_stem:
                    return True
        return False

    @classmethod
    def _js_ts_imports_target(
        cls,
        *,
        curr_file: Path,
        workspace_root: Path,
        target_resolved: Path,
        target_rel_no_ext: str,
        content: str,
    ) -> bool:
        """Check whether a JS/TS file imports or requires the target module."""
        target_no_ext = target_resolved.with_suffix("")
        for match in _JS_TS_IMPORT_RE.finditer(content):
            spec = next((g for g in match.groups() if g), "").strip()
            if not spec:
                continue
            spec_norm = spec.lower()
            if spec_norm.startswith("."):
                candidate = (curr_file.parent / spec).resolve()
                if candidate == target_no_ext or candidate == target_resolved:
                    return True
                if (candidate / "index") == target_no_ext:
                    return True
            else:
                spec_clean = PurePosixPath(spec_norm.lstrip("@/")).with_suffix("").as_posix()
                if spec_clean == target_rel_no_ext or target_rel_no_ext.endswith(f"/{spec_clean}"):
                    return True
        return False

    @classmethod
    def evaluate_file_deletion(
        cls,
        workspace_root: Path | str,
        file_path: str,
        *,
        inbound_graph_edges: Sequence[Any] | None = None,
    ) -> SafeDeletionCheckResult:
        """Validate whether file_path inside workspace_root is safe to delete."""
        root = Path(workspace_root).resolve()
        resolved = WorkspacePathGuard.resolve_within_workspace(root, file_path)

        if not resolved.exists():
            return SafeDeletionCheckResult(
                can_delete=False,
                file_path=file_path,
                blocking_reason=f"File does not exist: {file_path}",
            )

        norm_name = resolved.name.lower()
        rel_posix = resolved.relative_to(root).as_posix().lower()
        if norm_name in cls.PROTECTED_MANIFESTS or rel_posix in cls.PROTECTED_MANIFESTS:
            return SafeDeletionCheckResult(
                can_delete=False,
                file_path=file_path,
                blocking_reason=f"Cannot delete protected project manifest or configuration: '{resolved.name}'.",
            )

        stem = resolved.stem.lower()
        rel_no_ext = PurePosixPath(rel_posix).with_suffix("").as_posix()
        module_path = rel_no_ext.replace("/", ".")
        base_name = resolved.name.lower()

        inbound_imports: list[str] = []
        ci_references: list[str] = []
        test_references: list[str] = []

        # 0. Check explicit symbol/dependency graph edges when supplied
        for edge in inbound_graph_edges or ():
            target_attr = (
                getattr(edge, "target_file", None)
                or getattr(edge, "target", None)
                or getattr(edge, "callee_file", None)
                or (edge.get("target_file") if isinstance(edge, dict) else None)
            )
            source_attr = (
                getattr(edge, "source_file", None)
                or getattr(edge, "source", None)
                or getattr(edge, "caller_file", None)
                or (edge.get("source_file") if isinstance(edge, dict) else None)
            )
            if not target_attr or not source_attr:
                continue
            t_norm = str(target_attr).replace("\\", "/").lstrip("/").lower()
            s_norm = str(source_attr).replace("\\", "/").lstrip("/")
            if s_norm.lower() != rel_posix and (t_norm == rel_posix or PurePosixPath(t_norm).with_suffix("").as_posix() == rel_no_ext):
                if s_norm not in inbound_imports:
                    inbound_imports.append(s_norm)

        # Walk workspace to check references
        for parent, dirnames, filenames in os.walk(root):
            dirnames[:] = [
                d
                for d in dirnames
                if (not d.startswith(".") or d == ".github")
                and d not in ("__pycache__", "node_modules", ".venv", ".git")
            ]

            for fname in filenames:
                curr_file = Path(parent) / fname
                if curr_file == resolved:
                    continue

                curr_rel = curr_file.relative_to(root).as_posix()
                curr_rel_lower = curr_rel.lower()
                curr_dir_rel = PurePosixPath(curr_rel_lower).parent.as_posix()
                is_ci_file = ".github/workflows" in curr_rel_lower or curr_rel_lower.startswith(".gitlab-ci")
                is_test_file = (
                    curr_rel_lower.startswith(("tests/", "test/"))
                    or "/test/" in curr_rel_lower
                    or "/tests/" in curr_rel_lower
                    or fname.lower().startswith("test_")
                    or fname.lower().endswith((".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx", ".test.js", "_test.py"))
                )

                try:
                    content = curr_file.read_text(encoding="utf-8", errors="ignore")
                except OSError as exc:
                    logger.debug("Safe deletion scan skipped unreadable file '%s': %s", curr_rel, exc)
                    continue

                if is_ci_file:
                    if rel_posix in content.lower() or base_name in content.lower():
                        ci_references.append(curr_rel)
                elif is_test_file:
                    if curr_file.suffix.lower() in (".py", ".pyi"):
                        if cls._python_imports_target(
                            curr_file=curr_file,
                            curr_dir_rel=curr_dir_rel,
                            target_rel_posix=rel_posix,
                            target_module=module_path,
                            target_stem=stem,
                            content=content,
                        ):
                            test_references.append(curr_rel)
                    elif curr_file.suffix.lower() in (".ts", ".tsx", ".js", ".jsx"):
                        if rel_posix in content.lower() or cls._js_ts_imports_target(
                            curr_file=curr_file,
                            workspace_root=root,
                            target_resolved=resolved,
                            target_rel_no_ext=rel_no_ext,
                            content=content,
                        ):
                            test_references.append(curr_rel)
                    elif rel_posix in content.lower() or base_name in content.lower():
                        test_references.append(curr_rel)
                else:
                    if curr_file.suffix.lower() in (".py", ".pyi"):
                        if cls._python_imports_target(
                            curr_file=curr_file,
                            curr_dir_rel=curr_dir_rel,
                            target_rel_posix=rel_posix,
                            target_module=module_path,
                            target_stem=stem,
                            content=content,
                        ):
                            inbound_imports.append(curr_rel)
                    elif curr_file.suffix.lower() in (".ts", ".tsx", ".js", ".jsx"):
                        if cls._js_ts_imports_target(
                            curr_file=curr_file,
                            workspace_root=root,
                            target_resolved=resolved,
                            target_rel_no_ext=rel_no_ext,
                            content=content,
                        ):
                            inbound_imports.append(curr_rel)

        # Evaluate blocking criteria
        if inbound_imports:
            return SafeDeletionCheckResult(
                can_delete=False,
                file_path=file_path,
                blocking_reason=(
                    f"Forbidden: File has {len(inbound_imports)} inbound import reference(s) "
                    f"in source code (e.g., {inbound_imports[0]})."
                ),
                inbound_import_references=inbound_imports,
                ci_workflow_references=ci_references,
                test_references=test_references,
            )

        if ci_references:
            return SafeDeletionCheckResult(
                can_delete=False,
                file_path=file_path,
                blocking_reason=(
                    f"Forbidden: File is referenced in CI workflow '{ci_references[0]}'."
                ),
                inbound_import_references=inbound_imports,
                ci_workflow_references=ci_references,
                test_references=test_references,
            )

        if test_references:
            return SafeDeletionCheckResult(
                can_delete=False,
                file_path=file_path,
                blocking_reason=(
                    f"Forbidden: File is referenced by active test suite '{test_references[0]}'."
                ),
                inbound_import_references=inbound_imports,
                ci_workflow_references=ci_references,
                test_references=test_references,
            )

        return SafeDeletionCheckResult(
            can_delete=True,
            file_path=file_path,
        )


class CodeEditor:
    """AST-aware code modification engine performing validated patches and safe file edits."""

    def __init__(self, workspace_root: Path | str) -> None:
        self.workspace_root = Path(workspace_root).resolve()

    def validate_code_syntax(
        self,
        file_path: str,
        content: str,
    ) -> tuple[bool, str | None]:
        """Verify that content compiles cleanly without syntax errors before writing to disk."""
        return validate_syntax_content(file_path, content)

    def apply_patch(
        self,
        file_path: str,
        target_content: str,
        replacement_content: str,
        *,
        enforce_ast: bool = True,
    ) -> PatchResult:
        """Safely replace target_content with replacement_content, validated via AST compilation."""
        if not target_content:
            return PatchResult(
                success=False,
                file_path=file_path,
                error="Target content to replace cannot be empty.",
            )

        resolved = WorkspacePathGuard.resolve_within_workspace(self.workspace_root, file_path)
        if not resolved.exists():
            return PatchResult(
                success=False,
                file_path=file_path,
                error=f"Target file does not exist: '{file_path}'.",
            )

        try:
            current_content = resolved.read_text(encoding="utf-8")
        except Exception as read_err:
            return PatchResult(
                success=False,
                file_path=file_path,
                error=f"Failed to read '{file_path}': {redact(str(read_err))}",
            )

        if target_content not in current_content:
            return PatchResult(
                success=False,
                file_path=file_path,
                error=f"Target content block not found in '{file_path}'.",
            )

        count = current_content.count(target_content)
        proposed_content = current_content.replace(target_content, replacement_content, 1)

        # Pre-write AST and syntax compilation validation
        if enforce_ast:
            is_valid, syntax_err = self.validate_code_syntax(file_path, proposed_content)
            if not is_valid:
                logger.warning("ast_validation_failed_for_patch", extra={"file": file_path, "error": syntax_err})
                return PatchResult(
                    success=False,
                    file_path=file_path,
                    ast_valid=False,
                    syntax_error_details=syntax_err,
                    error=f"Proposed patch creates syntax defect in '{file_path}': {syntax_err}",
                )

        # Atomic write
        try:
            temp_file = resolved.with_suffix(f".tmp.{os.getpid()}")
            temp_file.write_text(proposed_content, encoding="utf-8")
            temp_file.replace(resolved)
        except Exception as write_err:
            return PatchResult(
                success=False,
                file_path=file_path,
                error=f"Failed to write patch to '{file_path}': {redact(str(write_err))}",
            )

        return PatchResult(
            success=True,
            file_path=file_path,
            occurrences_replaced=1,
            ast_valid=True,
        )

    def safe_delete_file(self, file_path: str) -> SafeDeletionCheckResult:
        """Validate all safety criteria and delete file if proven safe."""
        eval_result = SafeFileDeletionValidator.evaluate_file_deletion(self.workspace_root, file_path)
        if not eval_result.can_delete:
            return eval_result

        resolved = WorkspacePathGuard.resolve_within_workspace(self.workspace_root, file_path)
        try:
            resolved.unlink()
            return eval_result
        except Exception as exc:
            return SafeDeletionCheckResult(
                can_delete=False,
                file_path=file_path,
                blocking_reason=f"Failed to delete file from disk: {redact(str(exc))}",
            )

    def validate_unified_diff(
        self,
        unified_diff: str,
        *,
        apply_to_disk: bool = False,
        enforce_ast: bool = True,
    ) -> PatchResult:
        """Dry-run parse, path-guard, AST-validate, and optionally apply a unified diff."""
        if not unified_diff or not unified_diff.strip():
            return PatchResult(success=False, file_path="", error="Unified diff cannot be empty.")

        lines = unified_diff.splitlines(keepends=True)
        file_patches: list[tuple[str, bool, list[tuple[int, list[str]]]]] = []
        idx = 0
        old_header_path: str | None = None

        while idx < len(lines):
            line = lines[idx]
            if line.startswith("diff --git "):
                old_header_path = None
                idx += 1
                continue
            if line.startswith("--- "):
                old_header_path = line[4:].strip()
                if old_header_path.startswith("a/"):
                    old_header_path = old_header_path[2:]
                idx += 1
                continue
            if line.startswith("+++ "):
                new_path_raw = line[4:].strip()
                if new_path_raw.startswith("b/"):
                    new_path_raw = new_path_raw[2:]
                is_delete = new_path_raw == "/dev/null"
                rel_path = (old_header_path if is_delete else new_path_raw) or ""
                idx += 1
                hunks: list[tuple[int, list[str]]] = []
                while idx < len(lines) and not lines[idx].startswith(("diff --git ", "--- ")):
                    h_match = _DIFF_HUNK_HEADER_RE.match(lines[idx])
                    if not h_match:
                        idx += 1
                        continue
                    old_start = int(h_match.group(1))
                    idx += 1
                    hunk_lines: list[str] = []
                    while idx < len(lines) and not lines[idx].startswith(("diff --git ", "--- ", "@@ ")):
                        hunk_lines.append(lines[idx])
                        idx += 1
                    hunks.append((old_start, hunk_lines))
                file_patches.append((rel_path, is_delete, hunks))
                continue
            idx += 1

        if not file_patches:
            return PatchResult(success=False, file_path="", error="No valid file hunks found in unified diff.")

        staged_writes: list[tuple[Path, str, str]] = []
        staged_deletes: list[Path] = []
        total_hunks = 0

        for rel_path, is_delete, hunks in file_patches:
            if not rel_path or rel_path == "/dev/null":
                return PatchResult(success=False, file_path="", error="Invalid target file path in unified diff.")
            try:
                resolved = WorkspacePathGuard.resolve_within_workspace(self.workspace_root, rel_path)
            except Exception as exc:
                return PatchResult(success=False, file_path=rel_path, error=redact(str(exc)))

            if is_delete:
                del_res = SafeFileDeletionValidator.evaluate_file_deletion(self.workspace_root, rel_path)
                if not del_res.can_delete:
                    return PatchResult(success=False, file_path=rel_path, error=del_res.blocking_reason)
                staged_deletes.append(resolved)
                continue

            if resolved.exists():
                orig_lines = resolved.read_text(encoding="utf-8").splitlines(keepends=True)
            else:
                orig_lines = []

            updated_lines = list(orig_lines)
            line_offset = 0
            for old_start, hunk_lines in hunks:
                cursor = max(0, (old_start - 1) + line_offset) if old_start > 0 else 0
                expected_ctx = [
                    hl[1:]
                    for hl in hunk_lines
                    if hl.startswith((" ", "-"))
                ]
                # Exact or shifted search if line numbers shifted slightly
                if expected_ctx:
                    found_pos: int | None = None
                    if updated_lines[cursor : cursor + len(expected_ctx)] == expected_ctx:
                        found_pos = cursor
                    else:
                        stripped_expected = [l.rstrip("\r\n") for l in expected_ctx]
                        for scan in range(max(0, len(updated_lines) - len(expected_ctx) + 1)):
                            if [l.rstrip("\r\n") for l in updated_lines[scan : scan + len(expected_ctx)]] == stripped_expected:
                                found_pos = scan
                                break
                    if found_pos is None:
                        return PatchResult(
                            success=False,
                            file_path=rel_path,
                            error=f"Unified diff context mismatch in '{rel_path}' near line {old_start}.",
                        )
                    cursor = found_pos

                replacement_slice: list[str] = []
                consumed = 0
                for hl in hunk_lines:
                    if hl.startswith("\\"):
                        continue
                    prefix = hl[:1]
                    body = hl[1:]
                    if prefix == " ":
                        replacement_slice.append(body)
                        consumed += 1
                    elif prefix == "-":
                        consumed += 1
                    elif prefix == "+":
                        replacement_slice.append(body)

                updated_lines[cursor : cursor + consumed] = replacement_slice
                line_offset += len(replacement_slice) - consumed
                total_hunks += 1

            proposed_text = "".join(updated_lines)
            if enforce_ast:
                ok, err = self.validate_code_syntax(rel_path, proposed_text)
                if not ok:
                    return PatchResult(
                        success=False,
                        file_path=rel_path,
                        ast_valid=False,
                        syntax_error_details=err,
                        error=f"Unified diff introduces syntax defect in '{rel_path}': {err}",
                    )
            staged_writes.append((resolved, rel_path, proposed_text))

        if apply_to_disk:
            try:
                for target_path, _, new_text in staged_writes:
                    target_path.parent.mkdir(parents=True, exist_ok=True)
                    tmp_path = target_path.with_suffix(f".tmp.{os.getpid()}")
                    tmp_path.write_text(new_text, encoding="utf-8")
                    tmp_path.replace(target_path)
                for del_path in staged_deletes:
                    if del_path.exists():
                        del_path.unlink()
            except Exception as write_err:
                return PatchResult(
                    success=False,
                    file_path=file_patches[0][0],
                    error=f"Failed applying unified diff: {redact(str(write_err))}",
                )

        return PatchResult(
            success=True,
            file_path=file_patches[0][0],
            occurrences_replaced=total_hunks,
            ast_valid=True,
        )
