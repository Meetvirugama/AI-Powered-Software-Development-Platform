"""Concrete GitHub API service implementation.

This module provides :class:`GitHubService`, which implements
:class:`~app.integrations.github.base.GitHubIntegrationBase` against the
real GitHub REST API, and publishes the high-level PR and workflow interfaces
for Week 3.

Key responsibilities:
- Week 1: list_repositories, get_repository, list_branches, get_default_branch, clone_repository.
- Week 2: Source content retrieval, commit metadata, PR diffs via GitHubSourceService.
- Week 3 Day 1: Published interfaces (push_branch, create_pull_request, update_pull_request,
  get_pull_request_detail, create_issue_from_finding).
- Week 3 Day 2: Branch comparison, diff analysis, and blast radius input provider.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import re
import shutil
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote
from uuid import UUID

import httpx
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.http_client import get_shared_http_client
from app.core.errors import APIError, ErrorCode
from app.core.input_security import is_within
from app.integrations.github.cache import SourceRevisionCache
from app.integrations.github.client import GitHubClient
from app.integrations.github.schemas import PullRequestInfo
from app.models.github_installation import GitHubInstallation as DBGitHubInstallation
from app.core.secret_redaction import redact
from .base import (
    GitHubBranch,
    GitHubIssueData,
    GitHubInstallation,
    GitHubIntegrationBase,
    GitHubRepository,
    normalize_commit_sha,
)
from .exceptions import (
    GitHubAuthError,
    GitHubCloneError,
    GitHubInstallationRemovedError,
    GitHubNotFoundError,
    GitHubPermissionDeniedError,
    GitHubRateLimitError,
)
from .source_service import GitHubSourceService
from .token_manager import InstallationTokenManager

if TYPE_CHECKING:
    from redis.asyncio import Redis

logger = logging.getLogger(__name__)

# Default workspace root. All clones are confined to this directory.
_DEFAULT_WORKSPACE_ROOT = Path(tempfile.gettempdir()) / "ai_platform_workspaces"

_GITHUB_API_BASE = "https://api.github.com"
_GITHUB_API_VERSION = "2022-11-28"
_SAFE_OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")

# Sukun W3 Day 5 (B2): branch names used in `git push` and Draft PRs.
_SAFE_GIT_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
_PROTECTED_PUSH_BRANCHES: frozenset[str] = frozenset(
    {"main", "master", "develop", "dev", "release", "production", "prod", "staging"}
)
_GIT_PUSH_TIMEOUT_SECONDS = 120


class GitHubService(GitHubIntegrationBase, GitHubSourceService):
    """GitHub REST API and Workflow client for the AI-Powered Software Development Platform.

    Supports both low-level Git/REST operations (clone, branch, repo metadata)
    and high-level workflow automation (push_branch, draft PR creation, issue reporting).
    """

    def __init__(
        self,
        db_or_redis: Any = None,
        settings: Settings | None = None,
        workspace_root: Path | None = None,
        *,
        redis: "Redis | None" = None,
        db: Session | None = None,
        cache: SourceRevisionCache | None = None,
    ) -> None:
        if redis is not None:
            r = redis
            s = settings
            d = db or (db_or_redis if not hasattr(db_or_redis, "get") else None)
        elif settings is not None:
            r = db_or_redis
            s = settings
            d = db
        else:
            r = None
            s = None
            d = db or db_or_redis

        self._db: Session | None = d
        self._cache = cache if cache is not None else SourceRevisionCache()
        self._settings = s

        if r is not None and s is not None:
            self._token_manager: InstallationTokenManager | None = InstallationTokenManager(r, s)
        elif hasattr(s, "github_app_id"):
            self._token_manager = InstallationTokenManager(r, s)  # type: ignore[arg-type]
        else:
            self._token_manager = None

        self._workspace_root = (workspace_root or _DEFAULT_WORKSPACE_ROOT).resolve()
        self._workspace_root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_owner_and_repo(owner: str, repo: str) -> tuple[str, str]:
        clean_owner = (owner or "").strip()
        clean_repo = (repo or "").strip()
        if not _SAFE_OWNER_REPO_RE.match(clean_owner):
            raise ValueError(f"Invalid repository owner: {owner!r}")
        if not _SAFE_OWNER_REPO_RE.match(clean_repo):
            raise ValueError(f"Invalid repository name: {repo!r}")
        return clean_owner, clean_repo

    async def _resolve_headers(self, installation_id: int | None = None) -> dict[str, str]:
        """Return installation auth headers when  is supplied, else App JWT headers."""
        if installation_id is not None:
            return await self._installation_auth_headers(int(installation_id))
        return self._app_auth_headers()

    async def _post(
        self,
        url: str,
        headers: dict[str, str],
        json_body: dict[str, Any],
        installation_id: int | None = None,
    ) -> Any:
        """Perform a POST request and handle errors uniformly."""
        client = get_shared_http_client()
        response = await client.post(url, headers=headers, json=json_body, timeout=30.0)
        await self._handle_response_errors(response, installation_id)
        return response.json()

    def _app_auth_headers(self) -> dict[str, str]:
        """Return headers for GitHub App-level (JWT) requests."""
        if self._token_manager is None:
            raise RuntimeError("Token manager not configured for app auth.")
        app_jwt = self._token_manager._build_app_jwt()
        return {
            "Authorization": f"Bearer {app_jwt}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": _GITHUB_API_VERSION,
        }

    async def _installation_auth_headers(self, installation_id: int) -> dict[str, str]:
        """Return headers authenticated as the given installation."""
        if self._token_manager is None:
            raise RuntimeError("Token manager not configured for installation auth.")
        token = await self._token_manager.get_token(installation_id)
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": _GITHUB_API_VERSION,
        }

    async def _handle_response_errors(
        self,
        response: httpx.Response,
        installation_id: int | None = None,
    ) -> None:
        """Inspect an HTTP response and raise the appropriate exception.

        Implements Day 5 error handling:
        - 401 → invalidate cached token, raise :class:`GitHubAuthError`
        - 403 → raise :class:`GitHubPermissionDeniedError`
        - 404 → detect installation-removed vs. plain not-found
        - 429 → parse rate-limit headers, raise :class:`GitHubRateLimitError`
        """
        if response.is_success:
            return

        status = response.status_code

        if status == 401:
            if installation_id is not None and self._token_manager is not None:
                await self._token_manager.invalidate(installation_id)
            logger.warning("GitHub 401 for installation %s — token invalidated", installation_id)
            raise GitHubAuthError()

        if status == 403:
            body = response.json() if response.content else {}
            message = body.get("message", "Permission denied")
            # GitHub sends 403 with a specific message when an installation is blocked.
            if "installation" in message.lower() and "suspend" in message.lower():
                logger.warning("GitHub App installation suspended: %s", message)
                if installation_id is not None:
                    raise GitHubInstallationRemovedError(installation_id)
            raise GitHubPermissionDeniedError(message)

        if status == 404:
            body = response.json() if response.content else {}
            message = body.get("message", "Not found")
            if installation_id is not None and "installation" in message.lower():
                raise GitHubInstallationRemovedError(installation_id)
            raise GitHubNotFoundError(message)

        if status == 429:
            retry_after = int(response.headers.get("Retry-After", 60))
            reset_ts = response.headers.get("X-RateLimit-Reset")
            if reset_ts:
                reset_time = int(reset_ts)
                import time
                retry_after = max(retry_after, reset_time - int(time.time()))
            logger.warning("GitHub rate-limited — retry after %ds", retry_after)
            raise GitHubRateLimitError(retry_after_seconds=retry_after)

        # Generic fallback
        response.raise_for_status()

    async def _get(
        self,
        url: str,
        headers: dict[str, str],
        installation_id: int | None = None,
    ) -> dict:
        """Perform a GET request and handle errors uniformly."""
        client = get_shared_http_client()
        response = await client.get(url, headers=headers, timeout=30.0)
        await self._handle_response_errors(response, installation_id)
        return response.json()

    @staticmethod
    def _parse_repo(data: dict) -> GitHubRepository:
        updated_raw = data.get("updated_at")
        updated_at: datetime | None = None
        if updated_raw:
            updated_at = datetime.fromisoformat(updated_raw.replace("Z", "+00:00"))

        return GitHubRepository(
            id=data["id"],
            owner=data["owner"]["login"],
            name=data["name"],
            full_name=data["full_name"],
            description=data.get("description"),
            default_branch=data.get("default_branch") or "main",
            language=data.get("language"),
            private=bool(data.get("private", False)),
            html_url=data.get("html_url") or "",
            clone_url=data.get("clone_url") or "",
            updated_at=updated_at,
            size_kb=data.get("size", 0),
        )

    # ------------------------------------------------------------------
    # GitHubIntegrationBase implementation
    # ------------------------------------------------------------------

    async def get_installation(self, installation_id: int) -> GitHubInstallation:
        """Return metadata for a specific App installation."""
        url = f"{_GITHUB_API_BASE}/app/installations/{installation_id}"
        data = await self._get(url, self._app_auth_headers())

        installed_raw = data.get("created_at")
        installed_at = None
        if installed_raw:
            installed_at = datetime.fromisoformat(installed_raw.replace("Z", "+00:00"))

        return GitHubInstallation(
            installation_id=data["id"],
            account_login=data["account"]["login"],
            account_type=data["account"]["type"],
            permissions=data.get("permissions", {}),
            installed_at=installed_at,
        )

    async def list_repositories(self, installation_id: int) -> list[GitHubRepository]:
        """List all repositories accessible to this installation.

        Handles GitHub's pagination automatically (100 items per page).
        """
        headers = await self._installation_auth_headers(installation_id)
        repos: list[GitHubRepository] = []
        page = 1

        while True:
            url = f"{_GITHUB_API_BASE}/installation/repositories?per_page=100&page={page}"
            data = await self._get(url, headers, installation_id)
            batch = data.get("repositories", [])
            repos.extend(self._parse_repo(r) for r in batch)

            if len(batch) < 100:
                break
            page += 1

        logger.info(
            "Listed %d repositories for installation %d",
            len(repos),
            installation_id,
        )
        return repos

    async def get_repository(
        self,
        owner_or_installation_id: str | int,
        repo_or_id: str | int,
        *,
        installation_id: int | str | None = None,
    ) -> GitHubRepository:
        """Fetch full metadata for a single repository.

        Supports both:
          - (owner: str, repo: str) e.g. ("Meetvirugama", "SchoolWebPage")
          - (installation_id: int, repo_id: int) e.g. (171308854, 1119895424)
        """
        is_inst_id = isinstance(owner_or_installation_id, int) or (
            isinstance(owner_or_installation_id, str) and str(owner_or_installation_id).isdigit()
        )
        is_repo_id = isinstance(repo_or_id, int) or (
            isinstance(repo_or_id, str) and str(repo_or_id).isdigit()
        )

        if is_inst_id and is_repo_id:
            inst_id = int(owner_or_installation_id)
            repo_id = int(repo_or_id)
            headers = await self._installation_auth_headers(inst_id)
            url = f"{_GITHUB_API_BASE}/repositories/{repo_id}"
            data = await self._get(url, headers, inst_id)
            return self._parse_repo(data)

        headers = await self._repo_read_headers(installation_id)
        inst = int(installation_id) if installation_id is not None and str(installation_id).isdigit() else None
        url = f"{_GITHUB_API_BASE}/repos/{owner_or_installation_id}/{repo_or_id}"
        data = await self._get(url, headers, inst)
        return self._parse_repo(data)

    async def _repo_read_headers(self, installation_id: int | str | None) -> dict[str, str]:
        """Repository endpoints (/repos/...) reject App JWTs; they need an installation token."""
        if installation_id is not None and str(installation_id).isdigit():
            return await self._installation_auth_headers(int(installation_id))
        return self._app_auth_headers()

    async def list_branches(
        self,
        owner: str,
        repo: str,
        installation_id: int | str | None = None,
        max_pages: int = 10,
    ) -> list[GitHubBranch]:
        """Return the repository's branches (paginated, up to ``max_pages`` x 100)."""
        owner, repo = self._validate_owner_and_repo(owner, repo)
        headers = await self._repo_read_headers(installation_id)
        inst = int(installation_id) if installation_id is not None and str(installation_id).isdigit() else None
        branches: list[GitHubBranch] = []
        for page in range(1, max_pages + 1):
            url = f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/branches?per_page=100&page={page}"
            data = await self._get(url, headers, inst)
            batch = data if isinstance(data, list) else []
            branches.extend(
                GitHubBranch(
                    name=b["name"],
                    sha=(b.get("commit") or {}).get("sha", ""),
                    protected=b.get("protected", False),
                )
                for b in batch
                if isinstance(b, dict) and b.get("name")
            )
            if len(batch) < 100:
                break
        logger.debug("Listed %d branches for %s/%s", len(branches), owner, repo)
        return branches

    async def get_default_branch(
        self, owner: str, repo: str, installation_id: int | str | None = None
    ) -> str:
        """Return the name of the repository's default branch."""
        owner, repo = self._validate_owner_and_repo(owner, repo)
        headers = await self._repo_read_headers(installation_id)
        inst = int(installation_id) if installation_id is not None and str(installation_id).isdigit() else None
        data = await self._get(f"{_GITHUB_API_BASE}/repos/{owner}/{repo}", headers, inst)
        return str((data or {}).get("default_branch") or "main")

    async def get_branch_head_sha(
        self, owner: str, repo: str, branch: str, installation_id: int | str | None = None
    ) -> str | None:
        """Return the commit SHA at the tip of ``branch``."""
        from urllib.parse import quote

        owner, repo = self._validate_owner_and_repo(owner, repo)
        headers = await self._repo_read_headers(installation_id)
        inst = int(installation_id) if installation_id is not None and str(installation_id).isdigit() else None
        url = f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/branches/{quote(branch, safe='')}"
        data = await self._get(url, headers, inst)
        sha = ((data or {}).get("commit") or {}).get("sha")
        return str(sha) if sha else None

    async def list_commits(
        self,
        owner: str,
        repo: str,
        installation_id: int | str | None = None,
        *,
        branch: str | None = None,
        path: str | None = None,
        page: int = 1,
        per_page: int = 30,
    ) -> list[dict[str, Any]]:
        """Return recent commits (newest first) as compact dicts."""
        from urllib.parse import urlencode

        owner, repo = self._validate_owner_and_repo(owner, repo)
        headers = await self._repo_read_headers(installation_id)
        inst = int(installation_id) if installation_id is not None and str(installation_id).isdigit() else None
        params: dict[str, Any] = {"per_page": max(1, min(per_page, 100)), "page": max(1, page)}
        if branch:
            params["sha"] = branch
        if path:
            params["path"] = path
        data = await self._get(f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/commits?{urlencode(params)}", headers, inst)
        commits: list[dict[str, Any]] = []
        for item in data if isinstance(data, list) else []:
            commit = item.get("commit") or {}
            author = commit.get("author") or {}
            commits.append(
                {
                    "sha": item.get("sha", ""),
                    "message": (commit.get("message") or "").split("\n", 1)[0][:300],
                    "author_name": author.get("name"),
                    "author_login": (item.get("author") or {}).get("login"),
                    "authored_at": author.get("date"),
                    "html_url": item.get("html_url"),
                }
            )
        return commits

    async def list_pull_requests(
        self,
        owner: str,
        repo: str,
        installation_id: int | str | None = None,
        *,
        state: str = "open",
        page: int = 1,
        per_page: int = 30,
    ) -> list[dict[str, Any]]:
        """Return pull requests as compact dicts."""
        from urllib.parse import urlencode

        owner, repo = self._validate_owner_and_repo(owner, repo)
        if state not in {"open", "closed", "all"}:
            state = "open"
        headers = await self._repo_read_headers(installation_id)
        inst = int(installation_id) if installation_id is not None and str(installation_id).isdigit() else None
        params = {"state": state, "per_page": max(1, min(per_page, 100)), "page": max(1, page)}
        data = await self._get(f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/pulls?{urlencode(params)}", headers, inst)
        pulls: list[dict[str, Any]] = []
        for item in data if isinstance(data, list) else []:
            pulls.append(
                {
                    "number": item.get("number"),
                    "title": item.get("title", ""),
                    "state": item.get("state", ""),
                    "draft": bool(item.get("draft", False)),
                    "merged": bool(item.get("merged_at")),
                    "author_login": (item.get("user") or {}).get("login"),
                    "head_branch": (item.get("head") or {}).get("ref"),
                    "base_branch": (item.get("base") or {}).get("ref"),
                    "created_at": item.get("created_at"),
                    "updated_at": item.get("updated_at"),
                    "html_url": item.get("html_url"),
                }
            )
        return pulls

    async def _download_zipball(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        branch: str,
        target: Path,
    ) -> None:
        """Download and extract repository archive via GitHub REST API.

        Serves as the primary or fallback cloning strategy for environments
        where the Git CLI is not installed (e.g. minimal PaaS container runtimes
        such as Azure App Service or AWS Lambda).
        """
        token = await self._resolve_token(installation_id)
        encoded_ref = quote(branch, safe="/")
        url = f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/zipball/{encoded_ref}"

        logger.info("Downloading archive for %s/%s (branch=%s) from GitHub API", owner, repo, branch)

        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=180.0) as client:
                resp = await client.get(
                    url,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": _GITHUB_API_VERSION,
                    },
                )
                if resp.status_code == 404:
                    raise GitHubNotFoundError(f"Repository or branch not found: {owner}/{repo}@{branch}")
                if resp.status_code == 401:
                    if self._token_manager is not None:
                        await self._token_manager.invalidate(installation_id)
                    raise GitHubAuthError(f"Authentication failed for {owner}/{repo}: HTTP 401")
                if resp.status_code == 403:
                    raise GitHubPermissionDeniedError(f"Permission denied for {owner}/{repo}: HTTP 403")
                if resp.status_code != 200:
                    raise GitHubCloneError(
                        f"GitHub archive download failed for {owner}/{repo}: HTTP {resp.status_code}",
                        returncode=resp.status_code,
                    )
                zip_bytes = resp.content

            target.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                members = zf.infolist()
                prefix = members[0].filename.split("/")[0] + "/" if members and "/" in members[0].filename else ""
                for m in members:
                    if not m.filename.startswith(prefix) or m.filename == prefix:
                        continue
                    rel_path = m.filename[len(prefix):]
                    if not rel_path:
                        continue
                    dest = (target / rel_path).resolve()
                    if not is_within(target, dest):
                        continue
                    if m.is_dir():
                        dest.mkdir(parents=True, exist_ok=True)
                    else:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(m) as src, open(dest, "wb") as dst:
                            shutil.copyfileobj(src, dst)

            logger.info("Successfully extracted archive for %s/%s into %s", owner, repo, target)
        except (GitHubNotFoundError, GitHubAuthError, GitHubPermissionDeniedError, GitHubCloneError):
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            raise
        except Exception as exc:
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            raise GitHubCloneError(f"Failed to extract repository archive for {owner}/{repo}: {exc}") from exc

    @staticmethod
    def _git_https_auth_env(token: str) -> tuple[dict[str, str], str]:
        """Build isolated git subprocess environment using an ephemeral HTTP basic extraheader."""
        basic = base64.b64encode(f"x-access-token:{token.strip()}".encode("utf-8")).decode("ascii")
        env = {
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
            "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
        }
        return env, basic

    async def _run_git_clone_cmd(
        self,
        cmd: list[str],
        *,
        installation_id: int,
        owner: str,
        repo: str,
        branch: str,
        target: Path,
    ) -> None:
        """Execute an authenticated git command with credential isolation and single 401 retry."""
        for attempt in range(2):
            token = await self._resolve_token(installation_id)
            env, basic = self._git_https_auth_env(token)
            result = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            _, stderr = await asyncio.wait_for(result.communicate(), timeout=300)
            if result.returncode == 0:
                return

            stderr_text = stderr.decode(errors="replace").strip()
            stderr_text = stderr_text.replace(basic, "[REDACTED]").replace(token, "[REDACTED]")
            stderr_text = redact(stderr_text)
            lower_err = stderr_text.lower()
            is_auth_err = (
                "authentication failed" in lower_err
                or "could not read username" in lower_err
                or "http 401" in lower_err
                or "returned error: 401" in lower_err
            )
            if is_auth_err and attempt == 0 and self._token_manager is not None:
                await self._token_manager.invalidate(installation_id)
                if target.exists():
                    shutil.rmtree(target, ignore_errors=True)
                continue

            logger.error("git clone failed (rc=%d): %s", result.returncode, stderr_text)
            if ("Remote branch" in stderr_text and "not found" in stderr_text) or (
                "empty repository" in lower_err
            ):
                raise GitHubCloneError(
                    f"Repository '{owner}/{repo}' is empty or branch '{branch}' was not found on GitHub. Push at least one commit to GitHub and sync again.",
                    returncode=result.returncode,
                )
            clean_stderr = " ".join(line.strip() for line in stderr_text.splitlines() if line.strip())
            raise GitHubCloneError(
                f"git clone failed for {owner}/{repo}: {clean_stderr}",
                returncode=result.returncode,
            )

    async def _clone_with_git(
        self,
        *,
        installation_id: int,
        owner: str,
        repo: str,
        branch: str,
        target: Path,
        revision: str | None = None,
    ) -> None:
        """Clone a branch or fetch a pinned SHA-1/SHA-256 commit via authenticated git CLI."""
        clone_url = f"https://github.com/{owner}/{repo}.git"
        if revision:
            target.mkdir(parents=True, exist_ok=True)
            init_cmd = ["git", "-c", "core.hooksPath=/dev/null", "init"]
            if len(revision) == 64:
                init_cmd.append("--object-format=sha256")
            init_cmd.append(str(target))
            await self._run_git_clone_cmd(
                init_cmd, installation_id=installation_id, owner=owner, repo=repo, branch=branch, target=target
            )
            fetch_cmd = [
                "git",
                "-C",
                str(target),
                "-c",
                "credential.helper=",
                "-c",
                "core.hooksPath=/dev/null",
                "fetch",
                "--no-tags",
                "--depth=1",
                clone_url,
                revision,
            ]
            try:
                await self._run_git_clone_cmd(
                    fetch_cmd, installation_id=installation_id, owner=owner, repo=repo, branch=branch, target=target
                )
                checkout_cmd = ["git", "-C", str(target), "checkout", "--detach", "FETCH_HEAD"]
                await self._run_git_clone_cmd(
                    checkout_cmd, installation_id=installation_id, owner=owner, repo=repo, branch=branch, target=target
                )
                return
            except GitHubCloneError:
                if target.exists():
                    shutil.rmtree(target, ignore_errors=True)
                # Fall through to shallow branch clone if the remote disallows direct OID fetch.

        cmd = [
            "git",
            "-c",
            "credential.helper=",
            "-c",
            "core.hooksPath=/dev/null",
            "clone",
            "--depth=1",
            "--branch",
            branch,
            "--",
            clone_url,
            str(target),
        ]
        await self._run_git_clone_cmd(
            cmd, installation_id=installation_id, owner=owner, repo=repo, branch=branch, target=target
        )

    async def clone_repository(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        branch: str,
        workspace_path: str,
        *,
        archive_revision: str | None = None,
    ) -> str:
        """Shallow-clone a repository using a short-lived installation token.

        Supports both SHA-1 (40-hex) and SHA-256 (64-hex) repositories, private
        repositories, zipball fast-path extraction with git fallback, and full
        path/argument hardening.
        """
        target = Path(workspace_path).resolve()
        if not is_within(self._workspace_root, target) or target == self._workspace_root:
            raise ValueError(
                f"workspace_path '{workspace_path}' is outside the allowed "
                f"workspace root '{self._workspace_root}'."
            )

        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$", owner or ""):
            raise ValueError(f"Invalid repository owner: {owner!r}")
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$", repo or ""):
            raise ValueError(f"Invalid repository name: {repo!r}")
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,254}$", branch or "") or ".." in (branch or ""):
            raise ValueError(f"Invalid branch name: {branch!r}")

        normalized_revision: str | None = None
        if archive_revision:
            normalized_revision = normalize_commit_sha(archive_revision)
            if normalized_revision is None:
                raise ValueError("Archive revision must be a full commit SHA.")

        git_binary = shutil.which("git")
        if normalized_revision or not git_binary:
            logger.info("Using GitHub REST API archive download for %s/%s", owner, repo)
            zip_exc: Exception | None = None
            for attempt in range(2):
                try:
                    await self._download_zipball(
                        installation_id=installation_id,
                        owner=owner,
                        repo=repo,
                        branch=normalized_revision or branch,
                        target=target,
                    )
                    return str(target)
                except GitHubAuthError as exc:
                    zip_exc = exc
                    if attempt == 0:
                        continue
                except (GitHubNotFoundError, GitHubCloneError) as exc:
                    zip_exc = exc
                    break

            if normalized_revision and git_binary:
                logger.warning(
                    "GitHub zipball archive unavailable for %s/%s@%s (%s); falling back to git CLI",
                    owner,
                    repo,
                    normalized_revision,
                    zip_exc,
                )
            elif zip_exc is not None:
                raise zip_exc

        logger.info("Cloning %s/%s (branch=%s) into %s", owner, repo, branch, target)

        try:
            await self._clone_with_git(
                installation_id=installation_id,
                owner=owner,
                repo=repo,
                branch=branch,
                target=target,
                revision=normalized_revision,
            )
        except (FileNotFoundError, OSError) as err:
            logger.warning(
                "git execution failed (%s); falling back to GitHub API archive download for %s/%s",
                err,
                owner,
                repo,
            )
            await self._download_zipball(
                installation_id=installation_id,
                owner=owner,
                repo=repo,
                branch=normalized_revision or branch,
                target=target,
            )
            return str(target)
        except (asyncio.TimeoutError, GitHubCloneError):
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
                logger.warning("Cleaned up partial clone at %s", target)
            raise

        logger.info("Successfully cloned %s/%s to %s", owner, repo, target)
        return str(target)

    # ---------------------------------------------------------------------------
    # Week 3 Day 1: Published High-Level GitHub Service (Parth)
    # ---------------------------------------------------------------------------

    @staticmethod
    def _normalize_branch(name: str) -> str:
        return (name or "").strip().removeprefix("refs/heads/")

    @classmethod
    def _is_protected_branch(cls, name: str) -> bool:
        return cls._normalize_branch(name).lower() in _PROTECTED_PUSH_BRANCHES

    @classmethod
    def _validate_branch_name(cls, name: str, label: str) -> str:
        clean = cls._normalize_branch(name)
        if (
            not _SAFE_GIT_BRANCH_RE.match(clean)
            or ".." in clean
            or "//" in clean
            or "@{" in clean
            or clean.endswith((".lock", "/", "."))
        ):
            raise APIError(400, ErrorCode.INVALID_REQUEST, f"Invalid {label} branch name.")
        return clean

    async def push_branch(
        self,
        installation_id: UUID | str,
        owner: str,
        repo: str,
        local_branch: str,
        remote_branch: str,
        workspace_path: str | None = None,
    ) -> None:
        """Push an agent branch from the local workspace to GitHub remote.

        Rule 554: Only called after WAITING_PUSH_APPROVAL state receives explicit human approval.
        Rule 563: Direct push to main is strictly forbidden; must push to agent/task-*.

        Security (Sukun W3 Day 5, B2): the installation token is never placed in argv or in
        the remote URL. It is passed to git through environment config (an HTTP auth header),
        branch/owner/repo names are validated, pre-push hooks are skipped, and git errors are
        redacted before they are returned.
        """
        if self._is_protected_branch(remote_branch):
            raise APIError(
                400,
                ErrorCode.INVALID_REQUEST,
                "Direct push to default branch ('main'/'master') is strictly forbidden by team rules.",
            )

        clean_local = self._validate_branch_name(local_branch, "local")
        clean_remote = self._validate_branch_name(remote_branch, "remote")
        try:
            clean_owner, clean_repo = self._validate_owner_and_repo(owner, repo)
        except ValueError as exc:
            raise APIError(400, ErrorCode.INVALID_REQUEST, str(exc)) from exc

        if workspace_path is not None:
            ws = Path(workspace_path)
            if not ws.exists():
                raise APIError(400, ErrorCode.INVALID_REQUEST, "Workspace path does not exist.")

            token = await self._resolve_token(installation_id)
            basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
            remote_url = f"https://github.com/{clean_owner}/{clean_repo}.git"

            _SAFE_GIT_ENV_KEYS = (
                "PATH",
                "HOME",
                "TMPDIR",
                "TMP",
                "TEMP",
                "SYSTEMROOT",
                "LANG",
                "LC_ALL",
                "SSL_CERT_FILE",
                "SSL_CERT_DIR",
                "GIT_SSL_CAINFO",
            )
            env = {k: os.environ[k] for k in _SAFE_GIT_ENV_KEYS if k in os.environ}
            env.update(
                {
                    "GIT_TERMINAL_PROMPT": "0",
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                    "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
                }
            )

            proc = await asyncio.create_subprocess_exec(
                "git",
                "push",
                "--no-verify",
                remote_url,
                f"{clean_local}:refs/heads/{clean_remote}",
                cwd=str(ws),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _stdout, stderr = await asyncio.wait_for(
                    proc.communicate(), timeout=_GIT_PUSH_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError as exc:
                try:
                    proc.kill()
                except Exception as kill_exc:
                    logger.debug("Failed killing timed out git push process: %s", kill_exc)
                raise APIError(
                    502,
                    ErrorCode.SERVICE_UNAVAILABLE,
                    "Failed to push branch to GitHub: git push timed out.",
                ) from exc

            if proc.returncode != 0:
                err_text = (stderr or b"").decode("utf-8", errors="replace")
                for secret in (token, basic):
                    if secret:
                        err_text = err_text.replace(secret, "[REDACTED]")
                raise APIError(
                    502,
                    ErrorCode.SERVICE_UNAVAILABLE,
                    redact(f"Failed to push branch to GitHub: {err_text}").strip(),
                )

    async def create_pull_request(
        self,
        owner: str,
        repo: str,
        head: str,
        base: str,
        title: str,
        body: str,
        draft: bool = True,
        installation_id: UUID | str | None = None,
    ) -> PullRequestInfo:
        """Create a pull request on GitHub (Draft PR only, for agent safety).

        Security (Sukun W3 Day 5): agent PRs are always drafts, never come from a protected
        branch, and their title/body are redacted before they leave the platform.
        """
        if not draft:
            raise APIError(
                400,
                ErrorCode.INVALID_REQUEST,
                "Only Draft pull requests can be created by the platform (team rule: no auto-merge).",
            )
        if self._is_protected_branch(head):
            raise APIError(
                400,
                ErrorCode.INVALID_REQUEST,
                "A pull request cannot be opened from a protected branch.",
            )
        clean_head = self._validate_branch_name(head, "head")
        clean_base = self._validate_branch_name(base, "base")
        if clean_head.lower() == clean_base.lower():
            raise APIError(400, ErrorCode.INVALID_REQUEST, "Head and base branches must differ.")
        try:
            clean_owner, clean_repo = self._validate_owner_and_repo(owner, repo)
        except ValueError as exc:
            raise APIError(400, ErrorCode.INVALID_REQUEST, str(exc)) from exc

        token = await self._resolve_token(installation_id)
        client = GitHubClient(token)
        pr_data = await client.create_pull_request(
            owner=clean_owner,
            repo=clean_repo,
            head=clean_head,
            base=clean_base,
            title=redact(title or ""),
            body=redact(body or ""),
            draft=True,
        )
        return self._parse_pull_request(pr_data)

    async def update_pull_request(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        body: str | None = None,
        title: str | None = None,
        installation_id: UUID | str | None = None,
    ) -> PullRequestInfo:
        """Update PR body/description with review & verification summaries."""
        token = await self._resolve_token(installation_id)
        client = GitHubClient(token)
        pr_data = await client.update_pull_request(
            owner=owner,
            repo=repo,
            pr_number=pr_number,
            body=body,
            title=title,
        )
        return self._parse_pull_request(pr_data)

    async def get_pull_request_detail(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        installation_id: UUID | str | None = None,
    ) -> PullRequestInfo:
        """Retrieve pull request metadata by PR number."""
        token = await self._resolve_token(installation_id)
        client = GitHubClient(token)
        pr_data = await client.get_pull_request(owner=owner, repo=repo, pr_number=pr_number)
        return self._parse_pull_request(pr_data)

    async def create_issue_from_finding(
        self,
        owner: str,
        repo: str,
        title: str,
        body: str,
        labels: list[str] | None = None,
        assignees: list[str] | None = None,
        installation_id: UUID | str | None = None,
    ) -> dict[str, Any]:
        """Create a GitHub issue from an unaddressed review finding (Feature F-23)."""
        token = await self._resolve_token(installation_id)
        client = GitHubClient(token)
        issue_labels = list(labels or ["ai-finding"])
        return await client.create_issue(
            owner=owner,
            repo=repo,
            title=title,
            body=body,
            labels=issue_labels,
            assignees=assignees,
        )

    async def compare_branches(
        self,
        owner: str,
        repo: str,
        base: str,
        head: str,
        installation_id: UUID | str | None = None,
    ) -> dict[str, Any]:
        """Compare two branches or commits on GitHub and return diff information."""
        token = await self._resolve_token(installation_id)
        client = GitHubClient(token)
        return await client.compare_commits(owner, repo, base, head)

    async def get_branch(
        self,
        owner: str,
        repo: str,
        branch: str,
        installation_id: UUID | str | None = None,
    ) -> dict[str, Any]:
        """Retrieve branch metadata including commit SHA."""
        token = await self._resolve_token(installation_id)
        client = GitHubClient(token)
        clean_b = branch.removeprefix("refs/heads/")
        return await client.get_branch(owner, repo, clean_b)

    async def create_pull_request_review(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        body: str,
        event: str = "COMMENT",
        comments: list[dict[str, Any]] | None = None,
        commit_id: str | None = None,
        installation_id: UUID | str | None = None,
    ) -> dict[str, Any]:
        """Create a review on a pull request with an overall comment."""
        token = await self._resolve_token(installation_id)
        client = GitHubClient(token)
        return await client.create_pull_request_review(
            owner=owner,
            repo=repo,
            pr_number=pr_number,
            body=body,
            event=event,
            comments=comments,
            commit_id=commit_id,
        )

    async def list_pull_request_reviews(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        installation_id: UUID | str | None = None,
    ) -> list[dict[str, Any]]:
        """List reviews on a pull request."""
        token = await self._resolve_token(installation_id)
        client = GitHubClient(token)
        return await client.list_pull_request_reviews(owner=owner, repo=repo, pr_number=pr_number)

    async def list_pull_request_review_comments(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        installation_id: UUID | str | None = None,
    ) -> list[dict[str, Any]]:
        """List review comments on a pull request."""
        token = await self._resolve_token(installation_id)
        client = GitHubClient(token)
        return await client.list_pull_request_review_comments(owner=owner, repo=repo, pr_number=pr_number)

    async def get_pull_request_files(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        installation_id: UUID | str | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve list of files modified in a pull request."""
        token = await self._resolve_token(installation_id)
        client = GitHubClient(token)
        return await client.get_pull_request_files(owner, repo, pr_number)

    async def create_task_branch(
        self,
        owner: str,
        repo: str,
        task_id: UUID | str,
        base_revision: str | None = None,
        installation_id: UUID | str | None = None,
    ) -> dict[str, Any]:
        """Create an isolated task branch agent/task-{id} from base_revision (F33 / W3-04)."""
        import re
        from app.services.git_branch import format_agent_branch_name

        token = await self._resolve_token(installation_id)
        client = GitHubClient(token)
        branch_name = format_agent_branch_name(task_id)

        # Rule 563: Reject collision with protected branches
        if branch_name.lower() in {"main", "master", "develop", "production", "staging"}:
            raise APIError(400, ErrorCode.INVALID_REQUEST, f"Task branch {branch_name} conflicts with protected branch.")

        # Resolve base revision
        source_ref = (base_revision or "main").strip()
        sha: str | None = None
        if re.match(r"^[0-9a-fA-F]{7,64}$", source_ref):
            commit = await client.get_commit(owner, repo, source_ref)
            sha = commit.get("sha", source_ref)
        else:
            clean_b = source_ref.removeprefix("refs/heads/")
            branch = await client.get_branch(owner, repo, clean_b)
            sha = branch.get("commit", {}).get("sha")

        if not sha:
            raise APIError(500, ErrorCode.INTERNAL_SERVER_ERROR, f"Could not determine SHA for base {source_ref}")

        created_ref = await client.create_branch(owner, repo, branch_name, sha)
        return {"branch_name": branch_name, "base_branch": source_ref, "base_sha": sha, "ref": created_ref}

    # ------------------------------------------------------------------
    # Week 3 Day 1 (F31): GitHub Issue Integration
    # ------------------------------------------------------------------

    async def create_issue(
        self,
        owner: str,
        repo: str,
        title: str,
        body: str = "",
        labels: list[str] | None = None,
        installation_id: int | None = None,
    ) -> GitHubIssueData:
        """Create a GitHub issue using GitHub App tokens (Parth W3 Day 1 — F31)."""
        clean_owner, clean_repo = self._validate_owner_and_repo(owner, repo)
        safe_title = redact((title or "").strip())
        if not safe_title:
            raise ValueError("Issue title must not be empty.")
        safe_body = redact(body or "")
        safe_labels = [
            redact(str(lbl).strip()) for lbl in (labels or []) if str(lbl).strip()
        ]

        headers = await self._resolve_headers(installation_id)
        url = f"{_GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}/issues"
        payload: dict[str, Any] = {
            "title": safe_title,
            "body": safe_body,
        }
        if safe_labels:
            payload["labels"] = safe_labels

        data = await self._post(url, headers, payload, installation_id)
        return self._parse_issue(data)

    async def get_issue(
        self,
        owner: str,
        repo: str,
        issue_number: int,
        installation_id: int | None = None,
    ) -> GitHubIssueData:
        """Retrieve a single GitHub issue by number using GitHub App tokens (F31)."""
        clean_owner, clean_repo = self._validate_owner_and_repo(owner, repo)
        if not isinstance(issue_number, int) or isinstance(issue_number, bool) or issue_number < 1:
            raise ValueError("issue_number must be a positive integer.")

        headers = await self._resolve_headers(installation_id)
        url = f"{_GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}/issues/{issue_number}"
        data = await self._get(url, headers, installation_id)
        return self._parse_issue(data)

    async def list_issues(
        self,
        owner: str,
        repo: str,
        *,
        state: str = "open",
        installation_id: int | None = None,
    ) -> list[GitHubIssueData]:
        """List issues for a repository (filtering out pull requests returned by GitHub's issues endpoint)."""
        clean_owner, clean_repo = self._validate_owner_and_repo(owner, repo)
        safe_state = state if state in ("open", "closed", "all") else "open"

        headers = await self._resolve_headers(installation_id)
        url = f"{_GITHUB_API_BASE}/repos/{clean_owner}/{clean_repo}/issues?state={safe_state}&per_page=50"
        data = await self._get(url, headers, installation_id)
        if not isinstance(data, list):
            return []
        parsed = [self._parse_issue(item) for item in data if isinstance(item, dict)]
        return [issue for issue in parsed if not issue.is_pull_request]

    @staticmethod
    def _parse_issue(data: dict[str, Any]) -> GitHubIssueData:
        created_raw = data.get("created_at")
        updated_raw = data.get("updated_at")
        created_at = datetime.fromisoformat(created_raw.replace("Z", "+00:00")) if created_raw else None
        updated_at = datetime.fromisoformat(updated_raw.replace("Z", "+00:00")) if updated_raw else None

        raw_labels = data.get("labels", []) or []
        labels: list[str] = []
        for lbl in raw_labels:
            if isinstance(lbl, dict) and lbl.get("name"):
                labels.append(redact(str(lbl["name"])))
            elif isinstance(lbl, str):
                labels.append(redact(lbl))

        user_obj = data.get("user")
        author = user_obj.get("login") if isinstance(user_obj, dict) else None

        return GitHubIssueData(
            number=data.get("number", 0),
            title=redact(data.get("title", "")),
            body=redact(data.get("body", "")),
            state=data.get("state", "open"),
            html_url=data.get("html_url", ""),
            labels=labels,
            author=author,
            created_at=created_at,
            updated_at=updated_at,
            is_pull_request="pull_request" in data,
        )

    async def _resolve_token(self, installation_id: UUID | int | str | None) -> str:
        """Resolve installation token from DB installation_id or app token manager, failing closed."""
        if installation_id is None:
            raise GitHubAuthError("GitHub installation_id is required to resolve an installation token.")

        numeric_id: int | None = None
        raw_id_str = ""
        inst_uuid: UUID | None = None

        if isinstance(installation_id, int) and not isinstance(installation_id, bool):
            numeric_id = installation_id
            raw_id_str = str(installation_id)
        elif isinstance(installation_id, UUID):
            inst_uuid = installation_id
        elif isinstance(installation_id, str):
            cleaned = installation_id.strip()
            if not cleaned:
                raise GitHubAuthError("GitHub installation_id cannot be blank.")
            if cleaned.isdigit():
                numeric_id = int(cleaned)
                raw_id_str = cleaned
            else:
                try:
                    inst_uuid = UUID(cleaned)
                except ValueError:
                    raw_id_str = cleaned

        inst = None
        if inst_uuid is not None and self._db is not None:
            inst = self._db.get(DBGitHubInstallation, inst_uuid)
            if inst is not None:
                db_inst_id = str(getattr(inst, "installation_id", "") or "").strip()
                if db_inst_id:
                    raw_id_str = db_inst_id
                    if db_inst_id.isdigit():
                        numeric_id = int(db_inst_id)

        if self._token_manager is not None and numeric_id is not None:
            try:
                token = await self._token_manager.get_token(numeric_id)
                if token:
                    return token
            except Exception as exc:
                logger.debug("Failed getting token from token_manager for installation %s: %s", installation_id, exc)

        if inst and getattr(inst, "access_token", None):
            return str(inst.access_token)

        if raw_id_str:
            try:
                token = await GitHubClient.get_installation_token(raw_id_str)
                if token:
                    return str(token)
            except Exception as exc:
                raise GitHubAuthError(
                    f"Unable to mint GitHub installation token for '{raw_id_str}'."
                ) from exc

        raise GitHubAuthError("Unable to resolve GitHub installation token.")

    @staticmethod
    def _parse_pull_request(data: dict) -> PullRequestInfo:
        return GitHubSourceService._parse_pull_request(data)


# Re-export GitHubSourceService for backwards compatibility with Week 2 source routes
from .source_service import GitHubSourceService  # noqa: E402
