"""Shared secure workspace preparation utilities.

Provides a single auditable repository-copy policy used by ContainerBackend,
LocalSubprocessBackend, and WorkspaceManager so secret exclusion, symlink escape
rejection, and safe .git metadata handling are consistent across every code path.
"""

from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

# Safe template suffixes allowed for .env.* files
_SAFE_ENV_SUFFIXES: tuple[str, ...] = (
    ".example",
    ".sample",
    ".template",
    ".dist",
    ".default",
)

# Directories excluded from sandbox workspace copies (secrets, caches, heavy artifacts)
EXCLUDED_DIR_NAMES: frozenset[str] = frozenset({
    ".workspaces",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
    ".aws",
    ".ssh",
    ".gnupg",
    ".kube",
    ".docker",
})

# Exact secret / credential filenames always excluded from workspace copies
EXCLUDED_SECRET_FILENAMES: frozenset[str] = frozenset({
    ".env",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".git-credentials",
    "id_rsa",
    "id_rsa.pub",
    "id_ed25519",
    "id_ed25519.pub",
    "id_dsa",
    "id_ecdsa",
    "credentials.json",
    "gcloud-credentials.json",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
})

# Secret file extensions excluded from workspace copies
EXCLUDED_SECRET_EXTENSIONS: tuple[str, ...] = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
    ".kdbx",
)

_CREDENTIAL_URL_RE = re.compile(r"(https?://)([^/\s@]+@)", re.IGNORECASE)
_SENSITIVE_GIT_CONFIG_LINE_RE = re.compile(
    r"^\s*(extraheader|helper|password|token)\s*=",
    re.IGNORECASE,
)


def is_secret_filename(name: str) -> bool:
    """Return True if a filename matches a known secret, key, or credential pattern."""
    lower = name.strip().lower()
    if not lower:
        return False
    if lower in EXCLUDED_SECRET_FILENAMES:
        return True
    if lower.startswith(".env."):
        return not any(lower.endswith(suffix) for suffix in _SAFE_ENV_SUFFIXES)
    if lower.startswith("service-account") and lower.endswith(".json"):
        return True
    if lower.startswith("id_rsa") or lower.startswith("id_ed25519"):
        return True
    if any(lower.endswith(ext) for ext in EXCLUDED_SECRET_EXTENSIONS):
        return True
    return False


def is_excluded_workspace_entry(name: str, *, is_dir: bool) -> bool:
    """Return True if a repository entry should be excluded when provisioning a workspace."""
    if is_dir and name in EXCLUDED_DIR_NAMES:
        return True
    return is_secret_filename(name)


def is_escaping_symlink(entry_path: Path, source_root: Path) -> bool:
    """Return True if entry_path is a symlink resolving outside source_root (or unreadable)."""
    if not entry_path.is_symlink():
        return False
    try:
        resolved_root = source_root.resolve()
        resolved_target = entry_path.resolve()
        return not resolved_target.is_relative_to(resolved_root)
    except (OSError, RuntimeError, ValueError):
        return True


def sanitize_git_config_file(git_dir: Path) -> None:
    """Strip embedded credentials and auth headers from a copied .git/config file.

    Preserves branch, remote URL (sans credentials), and repository metadata required for
    git diff, checkout, commit, and branch operations.
    """
    config_path = git_dir / "config"
    if not config_path.is_file() or config_path.is_symlink():
        return
    try:
        raw_lines = config_path.read_text(encoding="utf-8", errors="replace").splitlines()
        cleaned_lines: list[str] = []
        for line in raw_lines:
            if _SENSITIVE_GIT_CONFIG_LINE_RE.match(line):
                continue
            cleaned_lines.append(_CREDENTIAL_URL_RE.sub(r"\1", line))
        config_path.write_text("\n".join(cleaned_lines) + "\n", encoding="utf-8")
    except OSError as exc:
        logger.debug("git_config_sanitize_skipped: %s", exc)


def copy_repository_safely(
    source_repo: Path,
    dest_dir: Path,
    *,
    include_git: bool = False,
) -> list[str]:
    """Copy source_repo into dest_dir excluding secrets, caches, and escaping symlinks.

    Returns the list of excluded relative paths for audit logging/testing.
    """
    excluded: list[str] = []
    resolved_root = source_repo.resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)

    def _ignore_fn(src_dir: str, names: list[str]) -> set[str]:
        ignored: set[str] = set()
        src_path = Path(src_dir)
        for name in names:
            candidate = src_path / name
            if name == ".git":
                ignored.add(name)
                continue
            if is_escaping_symlink(candidate, resolved_root):
                logger.warning(
                    "Skipping escaping symlink during workspace copy: %s",
                    candidate,
                )
                ignored.add(name)
                excluded.append(candidate.relative_to(resolved_root).as_posix())
                continue
            if is_excluded_workspace_entry(name, is_dir=candidate.is_dir()):
                ignored.add(name)
                try:
                    excluded.append(candidate.relative_to(resolved_root).as_posix())
                except ValueError:
                    excluded.append(name)
        return ignored

    for item in source_repo.iterdir():
        if item.name == ".git":
            if include_git and item.is_dir() and not item.is_symlink():
                git_dest = dest_dir / ".git"
                try:
                    shutil.copytree(
                        item,
                        git_dest,
                        symlinks=False,
                        ignore=shutil.ignore_patterns("worktrees", "*.lock"),
                        dirs_exist_ok=True,
                    )
                    sanitize_git_config_file(git_dest)
                except (shutil.Error, OSError) as exc:
                    logger.debug("git_metadata_copy_notice: %s", exc)
            continue

        if is_escaping_symlink(item, resolved_root):
            logger.warning("Skipping escaping symlink during workspace copy: %s", item)
            excluded.append(item.name)
            continue

        if is_excluded_workspace_entry(item.name, is_dir=item.is_dir()):
            excluded.append(item.name)
            continue

        target = dest_dir / item.name
        if item.is_dir():
            shutil.copytree(
                item,
                target,
                symlinks=True,
                ignore=_ignore_fn,
                dirs_exist_ok=True,
            )
        elif item.is_file() or item.is_symlink():
            shutil.copy2(item, target, follow_symlinks=False)

    return excluded
