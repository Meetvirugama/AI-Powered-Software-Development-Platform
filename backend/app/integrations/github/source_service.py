"""High-level GitHub source integration service.

This is Parth's primary deliverable: a service that the four Week 2 analysis
features (Explain, Bug Detection, Test Generation, Code Review) use to
retrieve authorized repository content.

Responsibilities
----------------
* Resolve a repository's installation token from the database.
* Retrieve file content with path-traversal protection and size limits.
* Retrieve the repository file tree.
* Retrieve commit metadata (list and detail).
* Retrieve pull-request diffs.
* Produce ``SourceReference`` objects so downstream consumers have a
  consistent handle to the exact code that was analyzed.

The service depends on:
- ``GitHubClient`` for HTTP calls.
- ``GitHubInstallation`` and ``Repository`` models for authorization.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from typing import Any, Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.core.errors import APIError, ErrorCode
from app.integrations.github.base import normalize_commit_sha
from app.integrations.github.cache import SourceRevisionCache
from app.integrations.github.client import GitHubAPIError, GitHubClient
from app.integrations.github.schemas import (
    BaseRevisionValidationResponse,
    CommitAuthor,
    CommitDetail,
    CommitFileChange,
    CommitListResponse,
    DiffStatus,
    FileContentRequest,
    FileContentResponse,
    FileDiffRange,
    FileTreeResponse,
    PullRequestDiffResponse,
    PullRequestFile,
    PullRequestInfo,
    RemoteIssueInfo,
    SourceReference,
    TaskBranchIsolationResponse,
    TreeEntry,
)
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

MAX_FILE_SIZE_BYTES = 1_000_000  # 1 MB
MAX_TREE_ENTRIES = 10_000
MAX_DIFF_FILES = 300


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class GitHubSourceService:
    """Authorized GitHub source integration for the analysis features.

    Usage::

        service = GitHubSourceService(db_session)

        # Retrieve a file from a repository the user owns
        content = await service.get_file_content(
            repository_id=repo_id,
            user_id=user_id,
            request=FileContentRequest(path="src/main.py"),
        )

        # The returned ``FileContentResponse`` includes a ``SourceReference``
        # that downstream services can embed in their analysis results.
    """

    def __init__(self, db: Session, cache: SourceRevisionCache | None = None) -> None:
        self._db = db
        if cache is not None:
            self._cache = cache
        else:
            try:
                from app.core.redis import get_redis
                self._cache = SourceRevisionCache(redis_client=get_redis())
            except Exception:
                self._cache = SourceRevisionCache()

    # ----- Authorization helpers -------------------------------------------

    def _get_authorized_repository(
        self,
        repository_id: UUID,
        user_id: UUID,
    ) -> Repository:
        """Load a repository, verifying the user owns it."""
        from sqlalchemy import select

        stmt = select(Repository).where(
            Repository.id == repository_id,
            Repository.user_id == user_id,
        )
        repository = self._db.execute(stmt).scalar_one_or_none()
        if repository is None:
            raise APIError(
                404,
                ErrorCode.REPOSITORY_NOT_FOUND,
                "Repository does not exist or you do not have access.",
            )
        return repository

    def _get_installation(self, installation_id: UUID) -> GitHubInstallation:
        """Load a GitHub App installation by ID."""
        installation = self._db.get(GitHubInstallation, installation_id)
        if installation is None:
            raise APIError(
                404,
                ErrorCode.NOT_FOUND,
                "GitHub App installation not found.",
            )
        return installation

    def _uses_async_db(self) -> bool:
        import inspect

        return inspect.iscoroutinefunction(getattr(self._db, "execute", None)) or (
            callable(self._db) and not hasattr(self._db, "execute")
        )

    async def _db_scalar_one_or_none(self, stmt: Any) -> Any:
        import inspect

        if callable(self._db) and not hasattr(self._db, "execute"):
            def _run_sync_factory() -> Any:
                with self._db() as s:
                    obj = s.execute(stmt).scalar_one_or_none()
                    if obj is not None and hasattr(s, "expunge"):
                        try:
                            s.expunge(obj)
                        except Exception as exp_exc:  # noqa: BLE001
                            logger.debug("github_source_expunge_failed", extra={"error": str(exp_exc)})
                    return obj

            candidate = self._db()
            if hasattr(candidate, "__aenter__"):
                async with candidate as s:
                    res = await s.execute(stmt)
                    return res.scalar_one_or_none()
            # Close the probe session and execute inside to_thread for non-SQLite/non-mock
            is_sqlite_or_mock = False
            try:
                bind = getattr(candidate, "bind", None)
                dialect_name = getattr(getattr(bind, "dialect", None), "name", None)
                is_sqlite_or_mock = (
                    getattr(candidate, "_is_mock_db", False) is True
                    or type(candidate).__module__.startswith("unittest.mock")
                    or not isinstance(dialect_name, str)
                    or dialect_name == "sqlite"
                )
            finally:
                if hasattr(candidate, "__exit__"):
                    candidate.__exit__(None, None, None)
                elif hasattr(candidate, "close"):
                    candidate.close()

            if is_sqlite_or_mock:
                return _run_sync_factory()
            return await asyncio.to_thread(_run_sync_factory)

        execute_fn = self._db.execute
        if inspect.iscoroutinefunction(execute_fn):
            res = await self._db.execute(stmt)
        else:
            res = self._db.execute(stmt)
        return res.scalar_one_or_none()

    async def _get_authorized_repository_async(
        self,
        repository_id: UUID,
        user_id: UUID,
    ) -> Repository:
        from sqlalchemy import select

        stmt = select(Repository).where(
            Repository.id == repository_id,
            Repository.user_id == user_id,
        )
        repository = await self._db_scalar_one_or_none(stmt)
        if repository is None:
            raise APIError(
                404,
                ErrorCode.REPOSITORY_NOT_FOUND,
                "Repository does not exist or you do not have access.",
            )
        return repository

    async def _get_installation_async(self, installation_id: UUID) -> GitHubInstallation:
        from sqlalchemy import select

        stmt = select(GitHubInstallation).where(GitHubInstallation.id == installation_id)
        installation = await self._db_scalar_one_or_none(stmt)
        if installation is None:
            raise APIError(
                404,
                ErrorCode.NOT_FOUND,
                "GitHub App installation not found.",
            )
        return installation

    async def _get_client(self, repository: Repository) -> GitHubClient:
        """Build an authenticated client for a repository."""
        if self._uses_async_db():
            installation = await self._get_installation_async(repository.installation_id)
        else:
            installation = self._get_installation(repository.installation_id)
        try:
            token = await GitHubClient.get_installation_token(
                installation.installation_id,
            )
        except GitHubAPIError as exc:
            raise APIError(
                502,
                ErrorCode.SERVICE_UNAVAILABLE,
                f"Failed to authenticate with GitHub: {exc}",
                retryable=exc.retryable,
            ) from exc
        return GitHubClient(token)

    @staticmethod
    def _validate_safe_git_ref(ref: str | None) -> str | None:
        """Validate a Git branch, tag, or commit ref against path traversal and parameter injection."""
        if ref is None:
            return None
        import re

        clean_ref = ref.strip()
        if not clean_ref:
            return None
        if (
            ".." in clean_ref
            or clean_ref.startswith("-")
            or clean_ref.startswith("/")
            or clean_ref.endswith("/")
            or "//" in clean_ref
            or any(c in clean_ref for c in ("?", "#", "\\", "\x00", "\r", "\n", "\t", " "))
            or not re.match(r"^[A-Za-z0-9._/-]{1,255}$", clean_ref)
        ):
            raise APIError(
                400,
                ErrorCode.INVALID_REQUEST,
                "Invalid Git ref format.",
            )
        return clean_ref

    async def resolve_commit_sha(
        self,
        repository: Repository,
        ref: str,
        client: GitHubClient,
    ) -> Optional[str]:
        """Resolve a branch or tag ref to its current commit SHA."""
        clean_ref = self._validate_safe_git_ref(ref) or "main"
        # Short-circuit full SHA-1 (40 hex) and SHA-256 (64 hex) commit hashes without extra API calls.
        normalized_sha = normalize_commit_sha(clean_ref)
        if normalized_sha is not None:
            return normalized_sha

        try:
            branch_data = await client.get_branch(repository.owner, repository.name, clean_ref)
            if isinstance(branch_data, dict):
                commit = branch_data.get("commit")
                if isinstance(commit, dict):
                    sha = commit.get("sha")
                    if isinstance(sha, str) and sha:
                        return sha
        except GitHubAPIError as exc:
            logger.debug("Failed resolving branch ref from get_branch: %s", exc)
            if exc.status_code in (401, 403) or exc.rate_limited:
                return None
        except Exception as exc:
            logger.debug("Failed resolving branch ref from get_branch: %s", exc)

        try:
            ref_data = await client.get_ref(repository.owner, repository.name, f"heads/{clean_ref}")
            if isinstance(ref_data, dict):
                obj = ref_data.get("object")
                if isinstance(obj, dict):
                    sha = obj.get("sha")
                    if isinstance(sha, str) and sha:
                        return sha
        except Exception as exc:
            logger.debug("Failed resolving branch ref from get_ref: %s", exc)

        return None

    def invalidate_cache(
        self,
        repository_id: UUID,
        revision: str | None = None,
        path: str | None = None,
    ) -> int:
        """Invalidate cached files for a repository."""
        if revision and path:
            self._cache.invalidate(repository_id, revision, path)
            return 1
        elif revision:
            return self._cache.invalidate_revision(repository_id, revision)
        else:
            return self._cache.invalidate_repository(repository_id)

    # ----- File content ----------------------------------------------------

    async def get_file_content(
        self,
        repository_id: UUID,
        user_id: UUID,
        request: FileContentRequest,
        allow_cache: bool = True,
    ) -> FileContentResponse:
        """Retrieve file content from an authorized repository with revision guarantees.

        Guarantees (Parth — Source Revision Correctness):
        - Ensures the API uses the intended file content for the requested ref or default branch.
        - Preserves complete revision information across responses and SourceReferences.
        - Handles deleted or inaccessible files with descriptive revision errors.
        - Prevents cached content from silently representing a different revision.
        """
        from app.core.input_security import require_safe_repo_path
        from app.core.secret_redaction import redact

        safe_path = require_safe_repo_path(request.path)
        request.path = safe_path
        safe_req_ref = self._validate_safe_git_ref(request.ref)
        if (
            request.start_line is not None
            and request.end_line is not None
            and request.end_line < request.start_line
        ):
            raise APIError(
                400,
                ErrorCode.INVALID_REQUEST,
                "end_line must be greater than or equal to start_line.",
            )

        t_total0 = time.perf_counter()
        if self._uses_async_db():
            repository = await self._get_authorized_repository_async(repository_id, user_id)
        else:
            repository = self._get_authorized_repository(repository_id, user_id)
        t_tok0 = time.perf_counter()
        client = await self._get_client(repository)
        token_ms = round((time.perf_counter() - t_tok0) * 1000.0, 2)
        ref = safe_req_ref or repository.default_branch or "main"

        # 1. Resolve commit SHA for mutable refs to prevent silent drift
        t_ref0 = time.perf_counter()
        commit_sha = await self.resolve_commit_sha(repository, ref, client)
        ref_resolve_ms = round((time.perf_counter() - t_ref0) * 1000.0, 2)

        # Candidate paths: exact normalized path, plus safe repo-prefix-stripped path when repo.name wraps it
        path_candidates = [request.path]
        repo_name = (getattr(repository, "name", None) or "").strip()
        if repo_name and request.path.startswith(f"{repo_name}/"):
            stripped_repo_path = request.path[len(repo_name) + 1 :]
            if stripped_repo_path:
                path_candidates.append(stripped_repo_path)

        # 2. Check SourceRevisionCache with revision integrity verification
        if allow_cache:
            for cache_path in path_candidates:
                cached = self._cache.get(
                    repository_id=repository_id,
                    revision=ref,
                    path=cache_path,
                    expected_commit_sha=commit_sha,
                )
                if cached is not None:
                    content = redact(cached["content"])
                    lines = content.splitlines(keepends=True)
                    total_lines = len(lines)
                    if request.start_line or request.end_line:
                        if request.start_line and request.start_line > total_lines:
                            content = ""
                            total_lines = 0
                        else:
                            start = (request.start_line or 1) - 1
                            end = min(request.end_line or total_lines, total_lines)
                            content = "".join(lines[start:end])
                            total_lines = max(0, end - start)

                    source_ref = SourceReference(
                        repository_id=str(repository_id),
                        file_path=cache_path,
                        start_line=request.start_line,
                        end_line=request.end_line,
                        revision=ref,
                        commit_sha=cached.get("commit_sha") or commit_sha,
                    )
                    logger.info(
                        "github_source_file_content_timing",
                        extra={
                            "repository_id": str(repository_id),
                            "path": cache_path,
                            "ref": ref,
                            "from_cache": True,
                            "token_ms": token_ms,
                            "ref_resolve_ms": ref_resolve_ms,
                            "content_fetch_ms": 0.0,
                            "total_ms": round((time.perf_counter() - t_total0) * 1000.0, 2),
                        },
                    )
                    return FileContentResponse(
                        path=cache_path,
                        content=content,
                        encoding="utf-8",
                        size_bytes=len(content.encode("utf-8")),
                        line_count=total_lines,
                        language=self._detect_language(cache_path),
                        sha=cached.get("blob_sha"),
                        commit_sha=cached.get("commit_sha") or commit_sha,
                        ref=ref,
                        is_binary=cached.get("is_binary", False),
                        from_cache=True,
                        truncated=cached.get("truncated", False),
                        source_reference=source_ref,
                    )

        # 3. Cache miss: fetch exact content from GitHub API (with safe repo-prefix fallback on 404)
        t_fetch0 = time.perf_counter()
        resolved_path = request.path
        data = None
        last_not_found: GitHubAPIError | None = None
        for idx, gh_path in enumerate(path_candidates):
            try:
                data = await client.get_file_content(
                    repository.owner,
                    repository.name,
                    gh_path,
                    ref=ref,
                )
                resolved_path = gh_path
                break
            except GitHubAPIError as exc:
                if exc.status_code == 404:
                    last_not_found = exc
                    if idx < len(path_candidates) - 1:
                        continue
                    logger.info(
                        "github_source_file_content_timing",
                        extra={
                            "repository_id": str(repository_id),
                            "path": request.path,
                            "ref": ref,
                            "from_cache": False,
                            "outcome": "not_found",
                            "token_ms": token_ms,
                            "ref_resolve_ms": ref_resolve_ms,
                            "content_fetch_ms": round((time.perf_counter() - t_fetch0) * 1000.0, 2),
                            "total_ms": round((time.perf_counter() - t_total0) * 1000.0, 2),
                        },
                    )
                    raise APIError(
                        404,
                        ErrorCode.NOT_FOUND,
                        f"File '{request.path}' was not found at revision '{ref}'. It may have been deleted, moved, or does not exist.",
                    ) from exc
                logger.warning(
                    "github_source_file_content_timing",
                    extra={
                        "repository_id": str(repository_id),
                        "path": gh_path,
                        "ref": ref,
                        "from_cache": False,
                        "outcome": f"error_{exc.status_code or 'unknown'}",
                        "token_ms": token_ms,
                        "ref_resolve_ms": ref_resolve_ms,
                        "content_fetch_ms": round((time.perf_counter() - t_fetch0) * 1000.0, 2),
                        "total_ms": round((time.perf_counter() - t_total0) * 1000.0, 2),
                    },
                )
                raise APIError(
                    exc.status_code if exc.status_code in (401, 403) else 502,
                    ErrorCode.SERVICE_UNAVAILABLE,
                    f"GitHub API error: {exc}",
                    retryable=exc.retryable,
                ) from exc

        content_fetch_ms = round((time.perf_counter() - t_fetch0) * 1000.0, 2)
        if data is None and last_not_found is not None:
            raise APIError(
                404,
                ErrorCode.NOT_FOUND,
                f"File '{request.path}' was not found at revision '{ref}'. It may have been deleted, moved, or does not exist.",
            )
        request.path = resolved_path

        # Validate response shape
        if not isinstance(data, dict):
            raise APIError(502, ErrorCode.SERVICE_UNAVAILABLE, "Unexpected GitHub response.")

        # Reject directories returned by the contents API
        if data.get("type") != "file":
            raise APIError(
                400,
                ErrorCode.INVALID_REQUEST,
                f"Path '{request.path}' is a {data.get('type')}, not a file at revision '{ref}'.",
            )

        # Decode content
        size = data.get("size", 0)
        truncated = size > MAX_FILE_SIZE_BYTES
        raw_content = data.get("content", "")
        encoding = data.get("encoding", "base64")
        is_binary = False

        if encoding == "base64":
            try:
                content_bytes = base64.b64decode(raw_content)
                is_binary = b"\x00" in content_bytes[:8000]
                content = content_bytes.decode("utf-8", errors="replace")
            except Exception:
                raise APIError(502, ErrorCode.SERVICE_UNAVAILABLE, "Failed to decode file content.")
        else:
            content = raw_content

        content = redact(content)
        blob_sha = data.get("sha")

        # 4. Cache full decoded file tagged with exact revision and commit_sha
        self._cache.set(
            repository_id=repository_id,
            revision=ref,
            path=request.path,
            data={
                "path": request.path,
                "content": content,
                "blob_sha": blob_sha,
                "size_bytes": size,
                "is_binary": is_binary,
                "truncated": truncated,
            },
            commit_sha=commit_sha,
        )

        # 5. Apply optional line-range filter
        lines = content.splitlines(keepends=True)
        total_lines = len(lines)
        if request.start_line or request.end_line:
            if request.start_line and request.start_line > total_lines:
                content = ""
                total_lines = 0
            else:
                start = (request.start_line or 1) - 1
                end = min(request.end_line or total_lines, total_lines)
                content = "".join(lines[start:end])
                total_lines = max(0, end - start)

        # 6. Preserve complete revision information
        source_ref = SourceReference(
            repository_id=str(repository_id),
            file_path=request.path,
            start_line=request.start_line,
            end_line=request.end_line,
            revision=ref,
            commit_sha=commit_sha,
        )

        logger.info(
            "github_source_file_content_timing",
            extra={
                "repository_id": str(repository_id),
                "path": request.path,
                "ref": ref,
                "from_cache": False,
                "outcome": "ok",
                "token_ms": token_ms,
                "ref_resolve_ms": ref_resolve_ms,
                "content_fetch_ms": content_fetch_ms,
                "total_ms": round((time.perf_counter() - t_total0) * 1000.0, 2),
            },
        )

        return FileContentResponse(
            path=request.path,
            content=content,
            encoding="utf-8",
            size_bytes=len(content.encode("utf-8")),
            line_count=total_lines,
            language=self._detect_language(request.path),
            sha=blob_sha,
            commit_sha=commit_sha,
            ref=ref,
            is_binary=is_binary,
            from_cache=False,
            truncated=truncated,
            source_reference=source_ref,
        )

    # ----- File tree -------------------------------------------------------

    async def get_file_tree(
        self,
        repository_id: UUID,
        user_id: UUID,
        *,
        ref: str | None = None,
    ) -> FileTreeResponse:
        """Retrieve the full file tree for an authorized repository."""
        safe_ref = self._validate_safe_git_ref(ref)
        repository = self._get_authorized_repository(repository_id, user_id)
        client = await self._get_client(repository)
        resolved_ref = safe_ref or repository.default_branch

        try:
            data = await client.get_file_tree(
                repository.owner,
                repository.name,
                ref=resolved_ref,
            )
        except GitHubAPIError as exc:
            if exc.status_code == 404:
                raise APIError(
                    404,
                    ErrorCode.NOT_FOUND,
                    f"Repository {repository.owner}/{repository.name} was not found on GitHub.",
                ) from exc
            raise APIError(
                502,
                ErrorCode.SERVICE_UNAVAILABLE,
                f"GitHub API error: {exc}",
                retryable=exc.retryable,
            ) from exc

        tree = data.get("tree", [])
        entries = [
            TreeEntry(
                path=item["path"],
                type=item.get("type", "blob"),
                size=item.get("size"),
                sha=item.get("sha"),
            )
            for item in tree[:MAX_TREE_ENTRIES]
        ]

        return FileTreeResponse(
            ref=resolved_ref,
            sha=data.get("sha"),
            entries=entries,
            truncated=data.get("truncated", False) or len(tree) > MAX_TREE_ENTRIES,
        )

    # ----- Commits ---------------------------------------------------------

    async def list_commits(
        self,
        repository_id: UUID,
        user_id: UUID,
        *,
        ref: str | None = None,
        path: str | None = None,
        per_page: int = 30,
        page: int = 1,
    ) -> CommitListResponse:
        """List commits for an authorized repository."""
        safe_ref = self._validate_safe_git_ref(ref)
        repository = self._get_authorized_repository(repository_id, user_id)
        client = await self._get_client(repository)

        try:
            data = await client.list_commits(
                repository.owner,
                repository.name,
                sha=safe_ref or repository.default_branch,
                path=path,
                per_page=per_page,
                page=page,
            )
        except GitHubAPIError as exc:
            if exc.status_code == 404:
                raise APIError(
                    404,
                    ErrorCode.NOT_FOUND,
                    f"Repository {repository.owner}/{repository.name} was not found on GitHub.",
                ) from exc
            raise APIError(
                502,
                ErrorCode.SERVICE_UNAVAILABLE,
                f"GitHub API error: {exc}",
                retryable=exc.retryable,
            ) from exc

        commits = [self._parse_commit_summary(item) for item in data]
        return CommitListResponse(
            commits=commits,
            page=page,
            per_page=per_page,
        )

    async def get_commit_detail(
        self,
        repository_id: UUID,
        user_id: UUID,
        sha: str,
    ) -> CommitDetail:
        """Get full commit detail including file changes."""
        import re

        clean_sha = (sha or "").strip()
        if not re.match(r"^[A-Za-z0-9._-]{4,64}$", clean_sha) or ".." in clean_sha:
            raise APIError(
                400,
                ErrorCode.INVALID_REQUEST,
                "Invalid commit SHA or ref format.",
            )
        repository = self._get_authorized_repository(repository_id, user_id)
        client = await self._get_client(repository)

        try:
            data = await client.get_commit(
                repository.owner,
                repository.name,
                clean_sha,
            )
        except GitHubAPIError as exc:
            if exc.status_code == 404:
                raise APIError(
                    404,
                    ErrorCode.NOT_FOUND,
                    f"Commit not found: {clean_sha}",
                ) from exc
            raise APIError(
                502,
                ErrorCode.SERVICE_UNAVAILABLE,
                f"GitHub API error: {exc}",
                retryable=exc.retryable,
            ) from exc

        return self._parse_commit_detail(data)

    # ----- Pull-request diffs ----------------------------------------------

    async def get_pull_request_diff(
        self,
        repository_id: UUID,
        user_id: UUID,
        pr_number: int,
    ) -> PullRequestDiffResponse:
        """Retrieve the full diff for a pull request."""
        if not isinstance(pr_number, int) or isinstance(pr_number, bool) or pr_number < 1:
            raise APIError(
                400,
                ErrorCode.INVALID_REQUEST,
                "Pull request number must be a positive integer.",
            )
        repository = self._get_authorized_repository(repository_id, user_id)
        client = await self._get_client(repository)

        try:
            pr_data = await client.get_pull_request(
                repository.owner,
                repository.name,
                pr_number,
            )
        except GitHubAPIError as exc:
            if exc.status_code == 404:
                raise APIError(
                    404,
                    ErrorCode.NOT_FOUND,
                    f"Pull request #{pr_number} not found.",
                ) from exc
            raise APIError(
                502,
                ErrorCode.SERVICE_UNAVAILABLE,
                f"GitHub API error: {exc}",
                retryable=exc.retryable,
            ) from exc

        try:
            files_data = await client.get_pull_request_files(
                repository.owner,
                repository.name,
                pr_number,
            )
        except GitHubAPIError as exc:
            if exc.status_code == 404:
                raise APIError(
                    404,
                    ErrorCode.NOT_FOUND,
                    f"Repository {repository.owner}/{repository.name} was not found on GitHub.",
                ) from exc
            raise APIError(
                502,
                ErrorCode.SERVICE_UNAVAILABLE,
                f"GitHub API error: {exc}",
                retryable=exc.retryable,
            ) from exc

        pr_info = self._parse_pull_request(pr_data)
        files = [self._parse_pr_file(f) for f in files_data[:MAX_DIFF_FILES]]

        total_additions = sum(f.additions for f in files)
        total_deletions = sum(f.deletions for f in files)

        return PullRequestDiffResponse(
            pull_request=pr_info,
            files=files,
            total_additions=total_additions,
            total_deletions=total_deletions,
            total_changes=total_additions + total_deletions,
        )

    async def get_pull_request_diff_ranges(
        self,
        repository_id: UUID,
        user_id: UUID,
        pr_number: int,
    ) -> list[FileDiffRange]:
        """Retrieve exact modified line ranges for files changed in a pull request.

        Parses unified diff patches from each PR file to provide symbol-level blast
        radius inputs (Week 3 Day 2).
        """
        from app.services.git_branch import parse_unified_diff

        pr_diff = await self.get_pull_request_diff(repository_id, user_id, pr_number)
        result: list[FileDiffRange] = []

        for pr_file in pr_diff.files:
            if pr_file.patch:
                parsed = parse_unified_diff(pr_file.patch)
                if parsed:
                    for f in parsed:
                        if f.file_path == "unknown":
                            f.file_path = pr_file.filename
                        f.status = pr_file.status
                    result.extend(parsed)
                else:
                    result.append(
                        FileDiffRange(
                            file_path=pr_file.filename,
                            status=pr_file.status,
                            diff_ranges=[],
                            additions=pr_file.additions,
                            deletions=pr_file.deletions,
                            patch=pr_file.patch,
                        )
                    )
            else:
                result.append(
                    FileDiffRange(
                        file_path=pr_file.filename,
                        status=pr_file.status,
                        diff_ranges=[],
                        additions=pr_file.additions,
                        deletions=pr_file.deletions,
                    )
                )

        return result


    async def list_pull_requests(
        self,
        repository_id: UUID,
        user_id: UUID,
        *,
        state: str = "open",
        per_page: int = 30,
        page: int = 1,
    ) -> list[PullRequestInfo]:
        """List pull requests for an authorized repository."""
        repository = self._get_authorized_repository(repository_id, user_id)
        client = await self._get_client(repository)

        try:
            data = await client.list_pull_requests(
                repository.owner,
                repository.name,
                state=state,
                per_page=per_page,
                page=page,
            )
        except GitHubAPIError as exc:
            if exc.status_code == 404:
                raise APIError(
                    404,
                    ErrorCode.NOT_FOUND,
                    f"Repository {repository.owner}/{repository.name} was not found on GitHub.",
                ) from exc
            raise APIError(
                502,
                ErrorCode.SERVICE_UNAVAILABLE,
                f"GitHub API error: {exc}",
                retryable=exc.retryable,
            ) from exc

        return [self._parse_pull_request(pr) for pr in data]

    # ----- Remote Issue Browsing (Issue #196) -------------------------------

    async def list_issues(
        self,
        repository_id: UUID,
        user_id: UUID,
        *,
        state: str = "open",
        per_page: int = 30,
        page: int = 1,
    ) -> list[RemoteIssueInfo]:
        """List remote issues for an authorized repository (Issue #196)."""
        repository = self._get_authorized_repository(repository_id, user_id)
        client = await self._get_client(repository)

        try:
            data = await client.list_issues(
                repository.owner,
                repository.name,
                state=state,
                per_page=per_page,
                page=page,
            )
        except GitHubAPIError as exc:
            if exc.status_code == 404:
                raise APIError(
                    404,
                    ErrorCode.NOT_FOUND,
                    f"Repository {repository.owner}/{repository.name} was not found on GitHub.",
                ) from exc
            raise APIError(
                502,
                ErrorCode.SERVICE_UNAVAILABLE,
                f"GitHub API error: {exc}",
                retryable=exc.retryable,
            ) from exc

        # Filter out pull requests which GitHub returns under /issues endpoint
        issues: list[RemoteIssueInfo] = []
        for item in data:
            if isinstance(item, dict) and not item.get("pull_request"):
                issues.append(self._parse_issue(item))
        return issues

    async def get_issue_detail(
        self,
        repository_id: UUID,
        user_id: UUID,
        issue_number: int,
    ) -> RemoteIssueInfo:
        """Get detail for a specific remote issue from an authorized repository (Issue #196)."""
        if not isinstance(issue_number, int) or issue_number < 1:
            raise APIError(
                400,
                ErrorCode.INVALID_REQUEST,
                "Issue number must be a positive integer.",
            )

        repository = self._get_authorized_repository(repository_id, user_id)
        client = await self._get_client(repository)

        try:
            data = await client.get_issue(
                repository.owner,
                repository.name,
                issue_number,
            )
        except GitHubAPIError as exc:
            if exc.status_code == 404:
                raise APIError(
                    404,
                    ErrorCode.NOT_FOUND,
                    f"Issue #{issue_number} was not found in repository {repository.owner}/{repository.name}.",
                ) from exc
            raise APIError(
                502,
                ErrorCode.SERVICE_UNAVAILABLE,
                f"GitHub API error: {exc}",
                retryable=exc.retryable,
            ) from exc

        return self._parse_issue(data)

    async def get_issue(
        self,
        repository_id: UUID,
        user_id: UUID,
        issue_number: int,
    ) -> Any:
        """Compatibility wrapper returning GitHubIssueData for IssueToTaskAdapter."""
        from app.integrations.github.base import GitHubIssueData

        detail = await self.get_issue_detail(repository_id, user_id, issue_number)
        return GitHubIssueData(
            number=detail.number,
            title=detail.title,
            body=detail.body or "",
            state=detail.state,
            html_url=detail.html_url or "",
            labels=detail.labels,
            author=detail.author,
            is_pull_request=detail.is_pull_request,
        )

    async def create_issue_for_repo(
        self,
        repository_id: UUID,
        user_id: UUID,
        title: str,
        body: str = "",
        labels: list[str] | None = None,
    ) -> Any:
        """Create a GitHub issue for an authorized repository via user/installation OAuth client."""
        from app.integrations.github.base import GitHubIssueData

        repository = self._get_authorized_repository(repository_id, user_id)
        client = await self._get_client(repository)
        data = await client.create_issue(
            repository.owner,
            repository.name,
            title=title,
            body=body,
            labels=labels,
        )
        detail = self._parse_issue(data)
        return GitHubIssueData(
            number=detail.number,
            title=detail.title,
            body=detail.body or "",
            state=detail.state,
            html_url=detail.html_url or "",
            labels=detail.labels,
            author=detail.author,
            is_pull_request=detail.is_pull_request,
        )

    @staticmethod
    def _parse_issue(data: dict) -> RemoteIssueInfo:
        """Parse remote issue metadata from the GitHub API response."""
        from app.core.secret_redaction import redact

        user = data.get("user", {})
        raw_body = data.get("body")
        raw_labels = data.get("labels", [])
        labels_list: list[str] = []
        for lbl in raw_labels:
            if isinstance(lbl, dict):
                labels_list.append(redact(lbl.get("name", "")))
            elif isinstance(lbl, str):
                labels_list.append(redact(lbl))

        return RemoteIssueInfo(
            number=data.get("number", 0),
            title=redact(data.get("title", "")),
            state=data.get("state", "open"),
            body=redact(raw_body) if raw_body else None,
            author=user.get("login") if isinstance(user, dict) else None,
            labels=labels_list,
            html_url=data.get("html_url"),
            created_at=data.get("created_at"),
            updated_at=data.get("updated_at"),
            closed_at=data.get("closed_at"),
            comments_count=data.get("comments", 0),
            is_pull_request=bool("pull_request" in data),
        )

    # ----- Week 3 Day 3: Task Branch Isolation & Base Revision Validation ----

    async def validate_base_revision(
        self,
        repository_id: UUID,
        user_id: UUID,
        base_revision: str,
    ) -> BaseRevisionValidationResponse:
        """Validate that a base revision exists in the repository and resolve its commit SHA."""
        from app.services.git_branch import GitBranchService

        repository = self._get_authorized_repository(repository_id, user_id)
        git_svc = GitBranchService(self._db)
        clean_ref, sha, ref_type = await git_svc.resolve_base_revision(
            repository_id=repository.id,
            base_revision=base_revision,
            user_id=user_id,
        )
        return BaseRevisionValidationResponse(
            repository_id=repository.id,
            base_revision=clean_ref,
            commit_sha=sha,
            ref_type=ref_type,
            is_valid=True,
        )

    async def setup_task_branch(
        self,
        repository_id: UUID,
        user_id: UUID,
        task_id: UUID | str,
        base_revision: str | None = None,
        workspace_path: str | None = None,
        create_workspace: bool = False,
    ) -> TaskBranchIsolationResponse:
        """Isolate task branch agent/task-{id} from base revision across GitHub and workspace."""
        from app.services.git_branch import GitBranchService

        repository = self._get_authorized_repository(repository_id, user_id)
        git_svc = GitBranchService(self._db)
        return await git_svc.setup_task_branch_isolation(
            repository_id=repository.id,
            task_id=task_id,
            base_revision=base_revision,
            workspace_path=workspace_path,
            user_id=user_id,
            create_workspace=create_workspace,
        )

    # ----- Private parsing helpers -----------------------------------------

    @staticmethod
    def _parse_commit_summary(data: dict) -> CommitDetail:
        """Parse a commit summary from the list-commits response."""
        from app.core.secret_redaction import redact

        commit_data = data.get("commit", {})
        author_data = commit_data.get("author", {})
        committer_data = commit_data.get("committer", {})
        return CommitDetail(
            sha=data.get("sha", ""),
            message=redact(commit_data.get("message", "")),
            author=CommitAuthor(
                name=author_data.get("name", "Unknown"),
                email=author_data.get("email"),
                date=author_data.get("date"),
            ),
            committer=CommitAuthor(
                name=committer_data.get("name", "Unknown"),
                email=committer_data.get("email"),
                date=committer_data.get("date"),
            ),
            parents=[p.get("sha", "") for p in data.get("parents", [])],
        )

    @staticmethod
    def _parse_commit_detail(data: dict) -> CommitDetail:
        """Parse a full commit response including file changes."""
        from app.core.secret_redaction import redact

        commit_data = data.get("commit", {})
        author_data = commit_data.get("author", {})
        committer_data = commit_data.get("committer", {})
        files_data = data.get("files", [])
        stats = data.get("stats")

        files = [
            CommitFileChange(
                filename=f.get("filename", ""),
                status=DiffStatus(f.get("status", "modified")),
                additions=f.get("additions", 0),
                deletions=f.get("deletions", 0),
                changes=f.get("changes", 0),
                patch=redact(f.get("patch")) if f.get("patch") else None,
            )
            for f in files_data
        ]

        return CommitDetail(
            sha=data.get("sha", ""),
            message=redact(commit_data.get("message", "")),
            author=CommitAuthor(
                name=author_data.get("name", "Unknown"),
                email=author_data.get("email"),
                date=author_data.get("date"),
            ),
            committer=CommitAuthor(
                name=committer_data.get("name", "Unknown"),
                email=committer_data.get("email"),
                date=committer_data.get("date"),
            ),
            parents=[p.get("sha", "") for p in data.get("parents", [])],
            files=files,
            stats=stats,
        )

    @staticmethod
    def _parse_pull_request(data: dict) -> PullRequestInfo:
        """Parse pull-request metadata from the GitHub API response."""
        from app.core.secret_redaction import redact

        user = data.get("user", {})
        base = data.get("base", {})
        head = data.get("head", {})
        raw_body = data.get("body")
        return PullRequestInfo(
            number=data.get("number", 0),
            title=redact(data.get("title", "")),
            state=data.get("state", "unknown"),
            draft=bool(data.get("draft", False)),
            author=user.get("login") if isinstance(user, dict) else None,
            base_ref=base.get("ref") if isinstance(base, dict) else None,
            head_ref=head.get("ref") if isinstance(head, dict) else None,
            base_sha=base.get("sha") if isinstance(base, dict) else None,
            head_sha=head.get("sha") if isinstance(head, dict) else None,
            created_at=data.get("created_at"),
            updated_at=data.get("updated_at"),
            merged_at=data.get("merged_at"),
            body=redact(raw_body) if raw_body else raw_body,
        )

    @staticmethod
    def _parse_pr_file(data: dict) -> PullRequestFile:
        """Parse a single file entry from the PR files response."""
        from app.core.secret_redaction import redact

        status_raw = data.get("status", "modified")
        try:
            status = DiffStatus(status_raw)
        except ValueError:
            status = DiffStatus.MODIFIED

        raw_patch = data.get("patch")
        return PullRequestFile(
            filename=data.get("filename", ""),
            status=status,
            additions=data.get("additions", 0),
            deletions=data.get("deletions", 0),
            changes=data.get("changes", 0),
            patch=redact(raw_patch) if raw_patch else raw_patch,
            previous_filename=data.get("previous_filename"),
            sha=data.get("sha"),
            contents_url=data.get("contents_url"),
        )

    @staticmethod
    def _detect_language(path: str) -> Optional[str]:
        """Best-effort language detection from file extension."""
        extension_map = {
            ".py": "Python",
            ".js": "JavaScript",
            ".ts": "TypeScript",
            ".tsx": "TypeScript",
            ".jsx": "JavaScript",
            ".java": "Java",
            ".go": "Go",
            ".rs": "Rust",
            ".rb": "Ruby",
            ".php": "PHP",
            ".c": "C",
            ".cpp": "C++",
            ".h": "C",
            ".hpp": "C++",
            ".cs": "C#",
            ".swift": "Swift",
            ".kt": "Kotlin",
            ".scala": "Scala",
            ".r": "R",
            ".sql": "SQL",
            ".sh": "Shell",
            ".bash": "Shell",
            ".yml": "YAML",
            ".yaml": "YAML",
            ".json": "JSON",
            ".xml": "XML",
            ".html": "HTML",
            ".css": "CSS",
            ".md": "Markdown",
            ".txt": "Text",
            ".toml": "TOML",
            ".ini": "INI",
            ".cfg": "INI",
            ".dockerfile": "Dockerfile",
        }
        # Extract extension
        dot_index = path.rfind(".")
        if dot_index == -1:
            basename = path.rsplit("/", 1)[-1].lower()
            if basename == "dockerfile":
                return "Dockerfile"
            if basename == "makefile":
                return "Makefile"
            return None
        ext = path[dot_index:].lower()
        return extension_map.get(ext)
