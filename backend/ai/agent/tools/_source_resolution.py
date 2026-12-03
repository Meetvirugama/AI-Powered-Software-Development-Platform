"""Shared source-path resolution and authorized GitHub fallback helpers for agent tools."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from app.integrations.github.source_service import GitHubSourceService
from app.services.source_resolver import (
    SourceResolver,
    _build_github_candidates,
    _normalize_rel,
)

from ai.agent.schemas import AgentToolContext

logger = logging.getLogger(__name__)

_DEFAULT_GITHUB_SOURCE_SERVICE = GitHubSourceService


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
    status: str = "ok"  # ok | github_fallback_unavailable | github_auth_failed | file_not_found | github_retrieval_failed | line_range_out_of_bounds | binary_file | timeout
    error_message: str | None = None
    commit_sha: str | None = None
    ref: str | None = None


def _candidate_github_paths(
    clean_path: str,
    repo_record: Any,
    resolved_db_path: str | None = None,
) -> list[str]:
    """Build ordered, safe GitHub Contents API path candidates."""
    candidates = list(
        _build_github_candidates(
            clean_path=clean_path,
            repo_record=repo_record,
            resolved_db_path=resolved_db_path,
        )
    )
    repo_name = (getattr(repo_record, "name", None) or "").strip()
    norm_clean = _normalize_rel(clean_path)
    if repo_name and norm_clean.startswith(f"{repo_name}/"):
        stripped = norm_clean[len(repo_name) + 1 :]
        if stripped and stripped not in candidates:
            candidates.append(stripped)
    return candidates


async def resolve_repository_file(
    db_session: Any,
    repository_id: UUID,
    clean_path: str,
) -> PathResolutionResult:
    """Resolve exact, repository-prefixed, or root-relative paths without ambiguous matches."""
    info = await SourceResolver(db_session).resolve_path_metadata(
        repository_id,
        clean_path,
        check_ownership=False,
    )
    return PathResolutionResult(
        file_record=info.file_record,
        repo_record=info.repo_record,
        resolved_path=info.resolved_path,
        ambiguity_candidates=info.ambiguity_candidates,
    )


async def fetch_github_fallback(
    context: AgentToolContext,
    file_path: str,
    start_line: int,
    end_line: int,
    *,
    repo_record: Any = None,
    resolved_db_path: str | None = None,
) -> GitHubFallbackResult:
    """Fetch bounded line range from GitHub through shared ``SourceResolver``."""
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

    gh_service = None
    if GitHubSourceService is not _DEFAULT_GITHUB_SOURCE_SERVICE:
        gh_service = GitHubSourceService(context.db_session)

    resolver = SourceResolver(
        context.db_session,
        github_source_service=gh_service,
    )
    target_path = resolved_db_path or file_path
    res = await resolver.read(
        context.repository_id,
        target_path,
        user_id=user_uuid,
        start_line=start_line,
        end_line=end_line,
        allow_github_fallback=True,
        skip_db_chunks=True,
        preloaded_repo=repo_record,
    )

    if res.ok:
        return GitHubFallbackResult(
            ok=True,
            file_path=res.file_path,
            content=res.content,
            start_line=res.start_line,
            end_line=res.end_line,
            total_file_lines=res.total_file_lines,
            status="ok",
            commit_sha=res.commit_sha,
            ref=res.ref,
        )

    mapped_status = str(res.status)
    if mapped_status == "unauthorized":
        mapped_status = "github_auth_failed"
    elif mapped_status in ("invalid_path", "invalid_range"):
        mapped_status = "github_retrieval_failed"

    return GitHubFallbackResult(
        ok=False,
        file_path=res.file_path or display_path,
        total_file_lines=res.total_file_lines,
        status=mapped_status,
        error_message=res.error_message,
        commit_sha=res.commit_sha,
        ref=res.ref,
    )
