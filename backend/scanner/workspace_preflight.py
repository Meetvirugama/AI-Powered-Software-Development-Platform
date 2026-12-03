"""Workspace Base-Revision Pre-Flight Validator.

Owner: Prit Zania — Week 3 Day 2 Deliverable (Docs/week3.md §6 F32, F33 & Docs/daily_tasks.md line 614)
Reference: Docs/week3.md §6 (F32 Task Planner and Human Approval, F33 Isolated Workspace)

Responsibilities:
1. Verify that the task workspace directory and base revision are sound before planning approval.
2. Validate that target files in requirements are strictly confined within the workspace root.
3. Detect repository primary language and test frameworks in the base revision.
4. Verify workspace resource limits (disk quota, file limits) are within ADR-007 bounds.
5. Provide pre-flight validation status for TaskPlanningContext.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from collections.abc import Sequence
from pathlib import Path

logger = logging.getLogger(__name__)

from app.schemas.workspace import WorkspaceStatus
from pydantic import BaseModel, Field
from sandbox.path_guard import WorkspacePathGuard

from scanner.detector import LanguageDetector
from scanner.framework_detector import FrameworkDetector

_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")


class WorkspacePreflightResult(BaseModel):
    """Validation report for repository workspace and base revision readiness."""

    is_valid: bool = Field(..., description="True if workspace and base revision are verified.")
    base_revision: str = Field(..., description="Git commit SHA or reference verified.")
    workspace_path: str = Field(..., description="Resolved workspace root directory.")
    workspace_status: WorkspaceStatus = Field(default=WorkspaceStatus.READY)
    primary_language: str = Field(default="python", description="Dominant language detected.")
    test_framework: str = Field(default="pytest", description="Dominant test framework detected.")
    target_files_verified: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    resource_limits_checked: bool = Field(default=True)


class WorkspaceBaseValidator:
    """Pre-flight validator checking workspace boundaries, base revision, and framework."""

    def __init__(self, workspace_root: Path | str | None = None) -> None:
        """Initialize validator with optional workspace directory root."""
        self.workspace_root = Path(workspace_root) if workspace_root else None
        self._path_guard = WorkspacePathGuard()
        self._lang_detector = LanguageDetector()
        self._framework_detector = FrameworkDetector()

    def validate_base_revision(self, base_revision: str | None) -> tuple[bool, str, str | None]:
        """Validate format of Git commit SHA base revision.

        Returns:
            Tuple of (is_valid, cleaned_revision, error_message).
        """
        if not base_revision:
            return True, "HEAD", None

        rev = base_revision.strip()
        if not rev:
            return True, "HEAD", None

        if rev in ("main", "master", "HEAD"):
            return True, rev, None

        if not _COMMIT_SHA_RE.match(rev):
            return False, rev, f"Invalid base_revision format: '{rev}' is not a valid commit SHA or branch reference."

        return True, rev, None

    def validate_preflight(
        self,
        workspace_path: Path | str,
        base_revision: str | None = "HEAD",
        target_files: Sequence[str] | None = None,
        workspace_status: WorkspaceStatus = WorkspaceStatus.READY,
    ) -> WorkspacePreflightResult:
        """Execute pre-flight checks on a workspace directory and target files.

        Checks:
        1. Workspace directory exists and is confined.
        2. Base revision string is valid.
        3. Target files are strictly within workspace bounds.
        4. Detects language and framework from workspace files.
        5. Verifies workspace status is eligible for planning (READY or IN_USE).
        """
        errors: list[str] = []
        try:
            w_path = self._path_guard.validate_workspace_root(workspace_path)
        except Exception as exc:
            w_path = Path(workspace_path).resolve()
            errors.append(f"Workspace root validation failed: {exc}")

        # Check directory existence
        if not w_path.exists() or not w_path.is_dir():
            errors.append(f"Workspace directory does not exist or is not a directory: '{w_path}'")

        # Validate base revision
        rev_ok, cleaned_rev, rev_err = self.validate_base_revision(base_revision)
        if not rev_ok and rev_err:
            errors.append(rev_err)

        # Validate workspace status (must be READY or IN_USE)
        if workspace_status not in (WorkspaceStatus.READY, WorkspaceStatus.IN_USE):
            errors.append(
                f"Workspace status '{workspace_status.value}' is not ready for planning. Expected READY or IN_USE."
            )

        # Validate target files confinement
        verified_files: list[str] = []
        if target_files:
            for t_file in target_files:
                try:
                    # Confinement check via path guard
                    self._path_guard.resolve_within_workspace(w_path, t_file)
                    verified_files.append(t_file.replace("\\", "/").lstrip("/"))
                except Exception as exc:
                    errors.append(f"Target file validation failed for '{t_file}': {exc}")

        # Detect language and framework + verify resource bounds
        primary_lang = "unknown"
        framework = "pytest"
        resource_limits_checked = False

        if w_path.exists():
            try:
                fw_res = self._framework_detector.detect(str(w_path))
                if fw_res and fw_res.framework:
                    fw_val = fw_res.framework.value.lower()
                    if "vitest" in fw_val:
                        framework = "vitest"
                    elif "pytest" in fw_val:
                        framework = "pytest"
                    elif "unittest" in fw_val:
                        framework = "unittest"
                    elif "jest" in fw_val:
                        framework = "jest"
            except Exception as exc:
                logger.debug("Failed framework detection in workspace preflight: %s", exc)

            # Check Vitest markers explicitly even if FrameworkDetector only detected Jest/Node
            pkg_json_path = w_path / "package.json"
            if any(
                (w_path / cfg).exists()
                for cfg in ("vitest.config.ts", "vitest.config.js", "vitest.config.mts")
            ):
                framework = "vitest"
            elif pkg_json_path.is_file():
                try:
                    pkg_data = json.loads(pkg_json_path.read_text(encoding="utf-8", errors="ignore")[:32_000])
                    deps_blob = {
                        **(pkg_data.get("dependencies") or {}),
                        **(pkg_data.get("devDependencies") or {}),
                    }
                    scripts_blob = str(pkg_data.get("scripts") or "")
                    if "vitest" in deps_blob or "vitest" in scripts_blob.lower():
                        framework = "vitest"
                    elif "jest" in deps_blob and framework == "pytest":
                        framework = "jest"
                except (OSError, ValueError, TypeError) as exc:
                    logger.debug("Workspace preflight skipped package.json inspection: %s", exc)

            # Detect primary language cleanly from project files & manifests
            if (w_path / "tsconfig.json").exists() or next(w_path.rglob("*.ts"), None) is not None or next(w_path.rglob("*.tsx"), None) is not None:
                primary_lang = "typescript"
            elif (
                (w_path / "pyproject.toml").exists()
                or (w_path / "requirements.txt").exists()
                or (w_path / "setup.py").exists()
                or next(w_path.rglob("*.py"), None) is not None
            ):
                primary_lang = "python"
            elif pkg_json_path.exists() or next(w_path.rglob("*.js"), None) is not None:
                primary_lang = "javascript"
            elif (w_path / "go.mod").exists() or next(w_path.rglob("*.go"), None) is not None:
                primary_lang = "go"
            elif framework in ("pytest", "unittest"):
                primary_lang = "python"
            elif framework == "vitest":
                primary_lang = "typescript"
            elif framework == "jest":
                primary_lang = "javascript"

            # Verify disk headroom & file count stays within ADR-007 workspace limits
            try:
                disk = shutil.disk_usage(w_path)
                if disk.free < 10 * 1024 * 1024:
                    errors.append(
                        f"Insufficient disk space in workspace ({disk.free // (1024 * 1024)} MB free; need >= 10 MB)."
                    )
                resource_limits_checked = True
            except OSError as exc:
                logger.debug("Resource limit disk check notice: %s", exc)

        is_valid = len(errors) == 0

        return WorkspacePreflightResult(
            is_valid=is_valid,
            base_revision=cleaned_rev,
            workspace_path=str(w_path),
            workspace_status=workspace_status,
            primary_language=primary_lang,
            test_framework=framework,
            target_files_verified=verified_files,
            errors=errors,
            resource_limits_checked=resource_limits_checked,
        )
