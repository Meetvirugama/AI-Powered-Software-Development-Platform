"""GitHub source integration API endpoints.

These endpoints expose Parth's GitHub source integration service to the
Repository Explorer UI and canonical task endpoints. All endpoints
require authentication and verify repository ownership.

Endpoints
---------
GET  /api/v1/repositories/{id}/source/tree                         — File tree
GET  /api/v1/repositories/{id}/source/file                         — File content
GET  /api/v1/repositories/{id}/source/commits                      — Commit list
GET  /api/v1/repositories/{id}/source/commits/{sha}                — Commit detail
GET  /api/v1/repositories/{id}/source/pulls                        — Pull-request list
GET  /api/v1/repositories/{id}/source/pulls/{pr}/diff              — PR diff
GET  /api/v1/repositories/{id}/source/issues                       — Issue list (remote GitHub issues)
GET  /api/v1/repositories/{id}/source/issues/{issue_number}        — Issue detail (remote GitHub issue)
GET  /api/v1/repositories/{id}/source/pr-metadata/{task_id}        — Retrieve prepared PR metadata
GET  /api/v1/repositories/{id}/source/diff-ranges/task/{task_id}   — Get task workspace diff ranges
ALL  /api/v1/repositories/{id}/source/task/*                       — Deprecated execution surface (410 Gone)
ALL  /api/v1/repositories/{id}/source/task-workspace/*             — Deprecated workspace execution surface (410 Gone)
"""

from __future__ import annotations

import re
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.api.v1.dependencies import require_min_role
from app.core.database import get_db
from app.core.errors import APIError, ErrorCode
from app.core.secret_redaction import redact_obj
from app.integrations.github.schemas import (
    AgentBranchRequest,
    AgentBranchResponse,
    CommitDetail,
    CommitListResponse,
    CommitStagingRequest,
    CommitStagingResponse,
    FileContentResponse,
    FileTreeResponse,
    PRMetadata,
    PullRequestDiffResponse,
    PullRequestInfo,
    RemoteIssueInfo,
    TaskDiffRanges,
)
from app.integrations.github.service import GitHubSourceService
from app.models.user import UserRole

router = APIRouter(prefix="/repositories", tags=["github-source"])

# Write operations (branch creation, commit staging, PR metadata) require at least DEVELOPER.
# Repository ownership alone is not enough: a VIEWER who owns a repository must stay read-only.
_REQUIRE_DEVELOPER = [Depends(require_min_role(UserRole.DEVELOPER))]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _request_user_id(request: Request) -> UUID:
    """Extract the authenticated user ID from request state."""
    try:
        return UUID(request.state.user_id)
    except (AttributeError, ValueError) as exc:
        raise APIError(401, ErrorCode.UNAUTHORIZED, "Invalid authenticated user.") from exc


# ---------------------------------------------------------------------------
# File tree
# ---------------------------------------------------------------------------

@router.get(
    "/{repository_id}/source/tree",
    response_model=FileTreeResponse,
    summary="Get repository file tree",
    description="Retrieve the full file tree for an authorized repository.",
)
async def get_file_tree(
    repository_id: UUID,
    request: Request,
    ref: str | None = Query(default=None, description="Git ref (branch, tag, SHA)"),
    db: Session = Depends(get_db),
) -> FileTreeResponse:
    service = GitHubSourceService(db)
    return await service.get_file_tree(
        repository_id,
        _request_user_id(request),
        ref=ref,
    )


# ---------------------------------------------------------------------------
# File content
# ---------------------------------------------------------------------------

@router.get(
    "/{repository_id}/source/file",
    response_model=FileContentResponse,
    summary="Get file content",
    description="Retrieve the content of a specific file from an authorized repository.",
)
async def get_file_content(
    repository_id: UUID,
    request: Request,
    path: str = Query(..., min_length=1, description="Relative file path"),
    ref: str | None = Query(default=None, description="Git ref (branch, tag, SHA)"),
    start_line: int | None = Query(default=None, ge=1, description="Start line (inclusive)"),
    end_line: int | None = Query(default=None, ge=1, description="End line (inclusive)"),
    db: Session = Depends(get_db),
) -> FileContentResponse:
    from app.integrations.github.schemas import FileContentRequest

    file_request = FileContentRequest(
        path=path,
        ref=ref,
        start_line=start_line,
        end_line=end_line,
    )
    service = GitHubSourceService(db)
    resp = await service.get_file_content(
        repository_id,
        _request_user_id(request),
        file_request,
    )
    return FileContentResponse.model_validate(redact_obj(resp.model_dump(mode="json")))


# ---------------------------------------------------------------------------
# Commits
# ---------------------------------------------------------------------------

@router.get(
    "/{repository_id}/source/commits",
    response_model=CommitListResponse,
    summary="List repository commits",
    description="List commits for an authorized repository with optional filters.",
)
async def list_commits(
    repository_id: UUID,
    request: Request,
    ref: str | None = Query(default=None, description="Branch, tag, or SHA"),
    path: str | None = Query(default=None, description="Filter by file path"),
    per_page: int = Query(default=30, ge=1, le=100),
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db),
) -> CommitListResponse:
    from app.core.input_security import require_safe_repo_path

    safe_path = require_safe_repo_path(path) if path is not None else None
    service = GitHubSourceService(db)
    resp = await service.list_commits(
        repository_id,
        _request_user_id(request),
        ref=ref,
        path=safe_path,
        per_page=per_page,
        page=page,
    )
    return CommitListResponse.model_validate(redact_obj(resp.model_dump(mode="json")))


@router.get(
    "/{repository_id}/source/commits/{sha}",
    response_model=CommitDetail,
    summary="Get commit detail",
    description="Get detailed commit information including file changes.",
)
async def get_commit_detail(
    repository_id: UUID,
    sha: str,
    request: Request,
    db: Session = Depends(get_db),
) -> CommitDetail:
    clean_sha = sha.strip()
    if not re.match(r"^[0-9a-fA-F]{7,64}$", clean_sha):
        raise APIError(
            400,
            ErrorCode.INVALID_REQUEST,
            "Invalid commit SHA format; expected a 7-to-64 character hexadecimal SHA.",
        )
    service = GitHubSourceService(db)
    resp = await service.get_commit_detail(
        repository_id,
        _request_user_id(request),
        clean_sha,
    )
    return CommitDetail.model_validate(redact_obj(resp.model_dump(mode="json")))


# ---------------------------------------------------------------------------
# Pull requests
# ---------------------------------------------------------------------------

@router.get(
    "/{repository_id}/source/pulls",
    response_model=list[PullRequestInfo],
    summary="List pull requests",
    description="List pull requests for an authorized repository.",
)
async def list_pull_requests(
    repository_id: UUID,
    request: Request,
    state: str = Query(default="open", pattern="^(open|closed|all)$"),
    per_page: int = Query(default=30, ge=1, le=100),
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db),
) -> list[PullRequestInfo]:
    service = GitHubSourceService(db)
    items = await service.list_pull_requests(
        repository_id,
        _request_user_id(request),
        state=state,
        per_page=per_page,
        page=page,
    )
    return [PullRequestInfo.model_validate(redact_obj(p.model_dump(mode="json"))) for p in items]


@router.get(
    "/{repository_id}/source/pulls/{pr_number}/diff",
    response_model=PullRequestDiffResponse,
    summary="Get pull-request diff",
    description="Retrieve the full diff for a pull request.",
)
async def get_pull_request_diff(
    repository_id: UUID,
    pr_number: int,
    request: Request,
    db: Session = Depends(get_db),
) -> PullRequestDiffResponse:
    if pr_number < 1:
        raise APIError(
            400,
            ErrorCode.INVALID_REQUEST,
            "Pull request number must be a positive integer.",
        )
    service = GitHubSourceService(db)
    resp = await service.get_pull_request_diff(
        repository_id,
        _request_user_id(request),
        pr_number,
    )
    return PullRequestDiffResponse.model_validate(redact_obj(resp.model_dump(mode="json")))


# ---------------------------------------------------------------------------
# Agent branch creation (Day 3 execution transition)
# ---------------------------------------------------------------------------

@router.post(
    "/{repository_id}/source/agent-branch",
    response_model=AgentBranchResponse,
    status_code=200,
    summary="Create agent branch for task execution",
    description="Triggered when task transitions to EXECUTING. Creates agent/task-{task_id} from main.",
    dependencies=_REQUIRE_DEVELOPER,
)
async def create_agent_branch_endpoint(
    repository_id: UUID,
    request: Request,
    body: AgentBranchRequest | None = None,
    task_id: str | None = Query(default=None, min_length=1, description="Task ID transitioning to EXECUTING"),
    base_branch: str | None = Query(default=None, description="Optional base branch (defaults to repo default)"),
    db: Session = Depends(get_db),
) -> AgentBranchResponse:
    from app.services.git_branch import GitBranchService

    effective_task_id = (body.task_id if body else None) or task_id
    if not effective_task_id:
        raise APIError(422, ErrorCode.INVALID_REQUEST, "task_id is required in request body or query parameter.")
    effective_base_branch = (body.base_branch if body and body.base_branch is not None else None) or base_branch

    service = GitBranchService(db)
    info = await service.on_task_executing(
        repository_id=repository_id,
        task_id=effective_task_id,
        user_id=_request_user_id(request),
        base_branch=effective_base_branch,
    )
    return AgentBranchResponse(
        branch_name=info.branch_name,
        base_branch=info.base_branch,
        base_sha=info.base_sha,
        status=info.status,
    )


# ---------------------------------------------------------------------------
# Day 4: Commit Staging
# ---------------------------------------------------------------------------

@router.post(
    "/{repository_id}/source/commit",
    response_model=CommitStagingResponse,
    summary="Stage and commit agent workspace changes",
    description="Creates a local Git commit on the agent branch in the workspace. No remote push is executed.",
    dependencies=_REQUIRE_DEVELOPER,
)
async def commit_workspace_changes_endpoint(
    repository_id: UUID,
    request: Request,
    payload: CommitStagingRequest,
    db: Session = Depends(get_db),
) -> CommitStagingResponse:
    from app.services.git_branch import GitBranchService

    service = GitBranchService(db)
    result = await service.commit(
        workspace_path=payload.workspace_path,
        commit_message=payload.commit_message,
        task_id=payload.task_id,
        repository_id=repository_id,
        user_id=_request_user_id(request),
        files=payload.files,
        author_name=payload.author_name,
        author_email=payload.author_email,
        allow_empty=payload.allow_empty,
    )
    resp = CommitStagingResponse(
        commit_sha=result.commit_sha,
        branch=result.branch,
        message=result.message,
        files_changed=result.files_changed,
        insertions=result.insertions,
        deletions=result.deletions,
        pushed=result.pushed,
    )
    return CommitStagingResponse.model_validate(redact_obj(resp.model_dump(mode="json")))


# ---------------------------------------------------------------------------
# Day 5: PR Metadata Preparation & Retrieval
# ---------------------------------------------------------------------------

@router.post(
    "/{repository_id}/source/pr-metadata",
    response_model=PRMetadata,
    summary="Prepare and persist PR metadata",
    description="Collects and stores branch, commit, test, and verification summaries required for Week 3 PR opening.",
    dependencies=_REQUIRE_DEVELOPER,
)
def prepare_pr_metadata_endpoint(
    repository_id: UUID,
    request: Request,
    payload: PRMetadata,
    db: Session = Depends(get_db),
) -> PRMetadata:
    from app.services.git_branch import GitBranchService

    service = GitBranchService(db)
    meta = service.prepare_pr_metadata(
        task_id=payload.task_id,
        repository_id=repository_id,
        branch=payload.branch,
        base_branch=payload.base_branch,
        changed_files=payload.changed_files,
        commit_message=payload.commit_message,
        test_summary=payload.test_summary,
        verification_summary=payload.verification_summary,
        user_id=_request_user_id(request),
        status=payload.status,
    )
    return PRMetadata.model_validate(redact_obj(meta.model_dump(mode="json")))


@router.get(
    "/{repository_id}/source/pr-metadata/{task_id}",
    response_model=PRMetadata,
    summary="Retrieve prepared PR metadata",
    description="Gets stored PR metadata for a specific agent task scoped to the authorized repository.",
)
def get_pr_metadata_endpoint(
    repository_id: UUID,
    task_id: UUID,
    request: Request,
    db: Session = Depends(get_db),
) -> PRMetadata:
    from app.services.git_branch import GitBranchService

    service = GitBranchService(db)
    meta = service.get_pr_metadata(
        task_id=task_id,
        user_id=_request_user_id(request),
        repository_id=repository_id,
    )
    return PRMetadata.model_validate(redact_obj(meta.model_dump(mode="json")))


# ---------------------------------------------------------------------------
# Diff Line Ranges (Consumed by frontend/src/services/tasks.ts)
# ---------------------------------------------------------------------------

@router.get(
    "/{repository_id}/source/diff-ranges/task/{task_id}",
    response_model=TaskDiffRanges,
    summary="Get task workspace diff line ranges",
    description="Inspects active task branch diff to supply affected line ranges for BlastRadiusEngine and Yug's affected-files API.",
)
async def get_task_diff_ranges_endpoint(
    repository_id: UUID,
    task_id: UUID,
    request: Request,
    base_branch: str | None = Query(default=None, description="Optional base branch"),
    workspace_path: str | None = Query(default=None, description="Optional workspace path"),
    db: Session = Depends(get_db),
) -> TaskDiffRanges:
    from app.services.git_branch import GitBranchService

    service = GitBranchService(db)
    summary = await service.get_task_diff_ranges(
        task_id=task_id,
        workspace_path=workspace_path,
        base_branch=base_branch,
        repository_id=repository_id,
        user_id=_request_user_id(request),
    )
    return TaskDiffRanges.model_validate(redact_obj(summary.model_dump(mode="json")))


# ---------------------------------------------------------------------------
# Remote Issues Browsing (Issue #196)
# ---------------------------------------------------------------------------

@router.get(
    "/{repository_id}/source/issues",
    response_model=list[RemoteIssueInfo],
    summary="List remote repository issues",
    description="List live remote issues for an authorized repository from GitHub.",
)
async def list_remote_issues(
    repository_id: UUID,
    request: Request,
    state: str = Query(default="open", pattern="^(open|closed|all)$"),
    per_page: int = Query(default=30, ge=1, le=100),
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db),
) -> list[RemoteIssueInfo]:
    service = GitHubSourceService(db)
    items = await service.list_issues(
        repository_id,
        _request_user_id(request),
        state=state,
        per_page=per_page,
        page=page,
    )
    return [RemoteIssueInfo.model_validate(redact_obj(item.model_dump(mode="json"))) for item in items]


@router.get(
    "/{repository_id}/source/issues/{issue_number}",
    response_model=RemoteIssueInfo,
    summary="Get remote issue detail",
    description="Retrieve details and body for a specific remote GitHub issue.",
)
async def get_remote_issue(
    repository_id: UUID,
    issue_number: int,
    request: Request,
    db: Session = Depends(get_db),
) -> RemoteIssueInfo:
    if issue_number < 1:
        raise APIError(
            400,
            ErrorCode.INVALID_REQUEST,
            "Issue number must be a positive integer.",
        )
    service = GitHubSourceService(db)
    item = await service.get_issue_detail(
        repository_id,
        _request_user_id(request),
        issue_number,
    )
    return RemoteIssueInfo.model_validate(redact_obj(item.model_dump(mode="json")))


# ---------------------------------------------------------------------------
# Deprecated Duplicate Task Execution Surfaces (Issue #196)
# ---------------------------------------------------------------------------

def _build_deprecated_task_source_response(request: Request) -> JSONResponse:
    canonical_target = "/api/v1/tasks"
    path = request.url.path
    return JSONResponse(
        status_code=410,
        content={
            "error": "DEPRECATED_ENDPOINT",
            "message": (
                f"The endpoint {path} has been deprecated and consolidated. "
                f"Please use the canonical /api/v1/tasks execution API."
            ),
            "canonical_endpoint": canonical_target,
        },
        headers={
            "X-Canonical-Endpoint": canonical_target,
            "Deprecation": "true",
        },
    )


async def deprecated_task_source_endpoint(
    repository_id: UUID,
    action: str,
    request: Request,
) -> JSONResponse:
    """Keep legacy task execution URLs available during migration."""
    return _build_deprecated_task_source_response(request)


# FastAPI generates one OpenAPI operation ID per route. Register each verb separately.
for legacy_surface in ("task", "task-workspace"):
    for method in ("GET", "POST", "PUT", "DELETE", "PATCH"):
        router.add_api_route(
            f"/{{repository_id}}/source/{legacy_surface}/{{action:path}}",
            deprecated_task_source_endpoint,
            methods=[method],
            name=("deprecated_task_workspace_source_endpoint" if legacy_surface == "task-workspace"
                  else "deprecated_task_source_endpoint"),
            deprecated=True,
            summary="Deprecated task execution endpoint",
            description="Use the canonical `/api/v1/tasks/{id}/*` endpoints.",
            status_code=410,
        )
