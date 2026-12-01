"""Shared source-path resolution and authorized GitHub fallback helpers for agent tools."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from app.core.errors import APIError
from app.core.secret_redaction import redact
from app.integrations.github.schemas import FileContentRequest
from app.integrations.github.source_service import GitHubSourceService
from app.models.repository import Repository
from app.models.repository_file import RepositoryFile as DBRepoFile
from sqlalchemy import select

from ai.agent.db import run_db_query
from ai.agent.schemas import AgentToolContext

logger = logging.getLogger(__name__)


@dataclass
class PathResolutionResult:
    """Result of resolving a requested file path against indexed repository files."""

    file_record: Any = None
    repo_record: Any = None
    resolved_path: str | None = None
    ambiguity_candidates: list[str] = field(default_factory=list)

    @property
    def is_ambiguous(self) -> bool:
        return len(self.ambiguity_candidates) > 1


@dataclass
class GitHubFallbackResult:
    """Outcome of authorized GitHub source fallback retrieval."""

    ok: bool
    file_path: str
    content: str | None = None
    start_line: int = 1
    end_line: int = 1
    total_file_lines: int = 0
    status: str = "ok"  # ok | github_fallback_unavailable | github_auth_failed | file_not_found | github_retrieval_failed | line_range_out_of_bounds | binary_file
    error_message: str | None = None
    commit_sha: str | None = None
    ref: str | None = None


def _normalize_rel(path: str) -> str:
    return path.replace("\\", "/").strip().lstrip("/")


def _candidate_github_paths(
    clean_path: str,
    repo_record: Any,
    resolved_db_path: str | None = None,
) -> list[str]:
    """Build ordered, safe GitHub Contents API path candidates."""
    candidates: list[str] = []
    if resolved_db_path:
        candidates.append(_normalize_rel(resolved_db_path))
    norm_clean = _normalize_rel(clean_path)
    if norm_clean and norm_clean not in candidates:
        candidates.append(norm_clean)

    repo_name = (getattr(repo_record, "name", None) or "").strip()
    if repo_name and norm_clean.startswith(f"{repo_name}/"):
        stripped = norm_clean[len(repo_name) + 1 :]
        if stripped and stripped not in candidates:
            candidates.append(stripped)

    if resolved_db_path is None and "/" in norm_clean:
        _, rest = norm_clean.split("/", 1)
        if rest and rest not in candidates and repo_name and norm_clean.startswith(f"{repo_name}/"):
            candidates.append(rest)
    elif resolved_db_path and repo_name:
        norm_resolved = _normalize_rel(resolved_db_path)
        if norm_resolved.startswith(f"{repo_name}/"):
            stripped_db = norm_resolved[len(repo_name) + 1 :]
            if stripped_db and stripped_db not in candidates:
                candidates.append(stripped_db)

    return candidates


async def resolve_repository_file(
    db_session: Any,
    repository_id: UUID,
    clean_path: str,
) -> PathResolutionResult:
    """Resolve exact, repository-prefixed, or root-relative paths without ambiguous matches."""
    repo_stmt = select(Repository).where(Repository.id == repository_id)
    repo_record = await run_db_query(db_session, repo_stmt, scalar_one=True)
    repo_name = (getattr(repo_record, "name", None) or "").strip()

    files_stmt = select(DBRepoFile).where(DBRepoFile.repository_id == repository_id)
    all_files = await run_db_query(db_session, files_stmt, scalar_one=False)
    by_path: dict[str, Any] = {
        _normalize_rel(getattr(f, "path", "")): f
        for f in (all_files or [])
        if getattr(f, "path", None)
    }

    norm = _normalize_rel(clean_path)
    if not by_path:
        return PathResolutionResult(file_record=None, repo_record=repo_record, resolved_path=norm)

    # 1. Exact normalized match
    if norm in by_path:
        rec = by_path[norm]
        return PathResolutionResult(file_record=rec, repo_record=repo_record, resolved_path=rec.path)

    # 2. Explicit repository-name prefix normalization
    if repo_name:
        if norm.startswith(f"{repo_name}/"):
            stripped_repo = norm[len(repo_name) + 1 :]
            if stripped_repo in by_path:
                rec = by_path[stripped_repo]
                return PathResolutionResult(file_record=rec, repo_record=repo_record, resolved_path=rec.path)
        else:
            prefixed = f"{repo_name}/{norm}"
            if prefixed in by_path:
                rec = by_path[prefixed]
                return PathResolutionResult(file_record=rec, repo_record=repo_record, resolved_path=rec.path)

    # 3. Root-relative path matching against stored archive/monorepo-prefixed files
    suffix_matches = [rec for p, rec in by_path.items() if p.endswith("/" + norm)]
    if len(suffix_matches) == 1:
        rec = suffix_matches[0]
        return PathResolutionResult(file_record=rec, repo_record=repo_record, resolved_path=rec.path)
    if len(suffix_matches) > 1:
        return PathResolutionResult(
            file_record=None,
            repo_record=repo_record,
            resolved_path=None,
            ambiguity_candidates=sorted(rec.path for rec in suffix_matches),
        )

    # 4. Safe single wrapper-prefix strip (only when first segment is NOT a real directory in the repo)
    if "/" in norm:
        first_seg, rest = norm.split("/", 1)
        first_is_real_dir = any(p.startswith(f"{first_seg}/") for p in by_path)
        if not first_is_real_dir and rest:
            if rest in by_path:
                rec = by_path[rest]
                return PathResolutionResult(file_record=rec, repo_record=repo_record, resolved_path=rec.path)
            rest_suffix_matches = [rec for p, rec in by_path.items() if p.endswith("/" + rest)]
            if len(rest_suffix_matches) == 1:
                rec = rest_suffix_matches[0]
                return PathResolutionResult(file_record=rec, repo_record=repo_record, resolved_path=rec.path)
            if len(rest_suffix_matches) > 1:
                return PathResolutionResult(
                    file_record=None,
                    repo_record=repo_record,
                    resolved_path=None,
                    ambiguity_candidates=sorted(rec.path for rec in rest_suffix_matches),
                )

    return PathResolutionResult(file_record=None, repo_record=repo_record, resolved_path=norm)


async def fetch_github_fallback(
    context: AgentToolContext,
    file_path: str,
    start_line: int,
    end_line: int,
    *,
    repo_record: Any = None,
    resolved_db_path: str | None = None,
) -> GitHubFallbackResult:
    """Fetch bounded line range from GitHub through authorized GitHubSourceService."""
    display_path = resolved_db_path or _normalize_rel(file_path)

    if context.db_session is None:
        return GitHubFallbackResult(
            ok=False,
            file_path=display_path,
            status="github_fallback_unavailable",
            error_message="GitHub source fallback unavailable without database session.",
        )

    if not context.user_id:
        return GitHubFallbackResult(
            ok=False,
            file_path=display_path,
            status="github_fallback_unavailable",
            error_message=(
                f"Indexed chunks unavailable for '{display_path}', and GitHub source fallback "
                "requires an authenticated user context."
            ),
        )

    try:
        user_uuid = context.user_id if isinstance(context.user_id, UUID) else UUID(str(context.user_id))
    except (ValueError, TypeError):
        return GitHubFallbackResult(
            ok=False,
            file_path=display_path,
            status="github_auth_failed",
            error_message="Invalid authenticated user identifier for GitHub source access.",
        )

    if repo_record is None:
        repo_stmt = select(Repository).where(Repository.id == context.repository_id)
        repo_record = await run_db_query(context.db_session, repo_stmt, scalar_one=True)

    ref = (
        getattr(repo_record, "last_indexed_commit_sha", None)
        or getattr(repo_record, "active_commit_sha", None)
        or getattr(repo_record, "default_branch", None)
    )
    candidates = _candidate_github_paths(
        clean_path=file_path,
        repo_record=repo_record,
        resolved_db_path=resolved_db_path,
    )
    if not candidates:
        candidates = [display_path]

    service = GitHubSourceService(context.db_session)
    last_api_error: APIError | None = None

    for candidate in candidates:
        try:
            resp = await service.get_file_content(
                repository_id=context.repository_id,
                user_id=user_uuid,
                request=FileContentRequest(path=candidate, ref=ref),
            )
        except APIError as api_exc:
            last_api_error = api_exc
            if api_exc.status_code == 404:
                continue
            msg_lower = (api_exc.message or "").lower()
            is_auth_failure = (
                api_exc.status_code in (401, 403)
                or "authenticate with github" in msg_lower
                or "installation not found" in msg_lower
                or "do not have access" in msg_lower
            )
            return GitHubFallbackResult(
                ok=False,
                file_path=candidate,
                status="github_auth_failed" if is_auth_failure else "github_retrieval_failed",
                error_message=api_exc.message,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "github_fallback_unexpected_error",
                extra={"repository_id": str(context.repository_id), "path": candidate, "error": str(exc)},
            )
            return GitHubFallbackResult(
                ok=False,
                file_path=candidate,
                status="github_retrieval_failed",
                error_message=redact(f"GitHub fallback failed for '{candidate}': {exc}"),
            )

        if resp.is_binary:
            return GitHubFallbackResult(
                ok=False,
                file_path=resp.path,
                status="binary_file",
                error_message=f"File '{resp.path}' is binary and cannot be inspected as source text.",
            )

        full_text = resp.content or ""
        full_lines = full_text.splitlines()
        total_lines = len(full_lines)

        if total_lines == 0:
            if start_line > 1:
                return GitHubFallbackResult(
                    ok=False,
                    file_path=resp.path,
                    total_file_lines=0,
                    status="line_range_out_of_bounds",
                    error_message=f"File '{resp.path}' is empty (0 lines); cannot read starting at line {start_line}.",
                )
            return GitHubFallbackResult(
                ok=True,
                file_path=resp.path,
                content="",
                start_line=1,
                end_line=0,
                total_file_lines=0,
                status="ok",
                commit_sha=resp.commit_sha,
                ref=resp.ref,
            )

        if start_line > total_lines:
            return GitHubFallbackResult(
                ok=False,
                file_path=resp.path,
                total_file_lines=total_lines,
                status="line_range_out_of_bounds",
                error_message=f"Requested start_line {start_line} exceeds file length ({total_lines} lines) for '{resp.path}'.",
            )

        actual_end = min(end_line, total_lines)
        sliced = redact("\n".join(full_lines[start_line - 1 : actual_end]))
        return GitHubFallbackResult(
            ok=True,
            file_path=resp.path,
            content=sliced,
            start_line=start_line,
            end_line=actual_end,
            total_file_lines=total_lines,
            status="ok",
            commit_sha=resp.commit_sha,
            ref=resp.ref,
        )

    # All candidate paths failed with 404
    err_detail = (
        last_api_error.message
        if last_api_error is not None
        else f"File '{display_path}' was not found in repository DB or GitHub."
    )
    status = "file_not_found"
    if last_api_error is not None and "do not have access" in (last_api_error.message or "").lower():
        status = "github_auth_failed"
    return GitHubFallbackResult(
        ok=False,
        file_path=display_path,
        status=status,
        error_message=err_detail,
    )
