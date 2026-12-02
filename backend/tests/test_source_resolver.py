"""Comprehensive tests for shared SourceResolver, SYNC-018 session isolation, and Explorer integration."""

from __future__ import annotations

import asyncio
import base64
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from ai.agent.db import run_db_query
from app.core.security import create_access_token
from app.integrations.github.cache import SourceRevisionCache
from app.integrations.github.client import GitHubAPIError
from app.models.code_chunk import CodeChunk as DBCodeChunk
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile as DBRepoFile
from app.models.user import User
from app.services.source_resolver import SourceResolver
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session


def _seed_user_and_repo(
    db_session: Session,
    *,
    name: str = "demo-repo",
    sync_status: SyncStatus = SyncStatus.SYNCED,
    file_count: int = 0,
    chunk_count: int = 0,
    last_sync_error: str | None = None,
) -> tuple[User, GitHubInstallation, Repository]:
    user = User(
        id=uuid4(),
        github_id=f"gh-{uuid4().hex[:8]}",
        login=f"user-{uuid4().hex[:6]}",
        email="owner@example.com",
    )
    db_session.add(user)
    db_session.flush()

    installation = GitHubInstallation(
        id=uuid4(),
        user_id=user.id,
        installation_id="554433",
        account_login=user.login,
        permissions={"contents": "read"},
    )
    db_session.add(installation)
    db_session.flush()

    repo = Repository(
        id=uuid4(),
        user_id=user.id,
        installation_id=installation.id,
        github_repo_id=f"repo-{uuid4().hex[:8]}",
        owner=user.login,
        name=name,
        default_branch="main",
        language="Python",
        sync_status=sync_status,
        file_count=file_count,
        chunk_count=chunk_count,
        last_sync_error=last_sync_error,
        last_indexed_commit_sha="a" * 40,
    )
    db_session.add(repo)
    db_session.commit()
    return user, installation, repo


def _add_file_with_chunks(
    db_session: Session,
    repo_id,
    path: str,
    lines: list[str],
    *,
    chunk_start: int = 1,
    chunk_end: int | None = None,
    with_chunks: bool = True,
) -> DBRepoFile:
    content = "\n".join(lines)
    file_row = DBRepoFile(
        id=uuid4(),
        repository_id=repo_id,
        path=path,
        language="Python",
        size_bytes=len(content.encode("utf-8")),
        line_count=len(lines),
        content_hash=f"hash-{uuid4().hex[:8]}",
    )
    db_session.add(file_row)
    db_session.flush()

    if with_chunks and lines:
        c_end = chunk_end if chunk_end is not None else len(lines)
        chunk_text = "\n".join(lines[chunk_start - 1 : c_end])
        db_session.add(
            DBCodeChunk(
                id=uuid4(),
                repository_id=repo_id,
                file_id=file_row.id,
                symbol_id=None,
                content=chunk_text,
                token_count=max(1, len(chunk_text.split())),
                embedding=[0.0] * 768,
                start_line=chunk_start,
                end_line=c_end,
                content_hash=f"ch-{uuid4().hex[:8]}",
                chunk_metadata={"file_path": path, "chunk_type": "block"},
            )
        )
    db_session.commit()
    return file_row


@pytest.mark.asyncio
async def test_source_resolver_db_chunk_hit_full_and_partial_range(db_session: Session) -> None:
    user, _, repo = _seed_user_and_repo(db_session)
    sample_lines = [
        "import os",
        "API_KEY = 'sk-proj-abcdefghijklmnopqrstuvwxyz123456'",
        "def add(a, b):",
        "    return a + b",
        "print(add(1, 2))",
    ]
    file_row = _add_file_with_chunks(db_session, repo.id, "src/math_utils.py", sample_lines)

    resolver = SourceResolver(db_session)

    full = await resolver.read(repo.id, "src/math_utils.py", user_id=user.id)
    assert full.ok is True
    assert full.provenance == "db_chunk"
    assert full.status == "ok"
    assert full.file_id == file_row.id
    assert full.total_file_lines == 5
    assert "def add(a, b):" in (full.content or "")
    assert "sk-proj-abcdefghijklmnopqrstuvwxyz123456" not in (full.content or "")

    partial = await resolver.read(
        repo.id,
        "src/math_utils.py",
        user_id=user.id,
        start_line=3,
        end_line=4,
    )
    assert partial.ok is True
    assert partial.provenance == "db_chunk"
    assert partial.start_line == 3
    assert partial.end_line == 4
    assert partial.content == "def add(a, b):\n    return a + b"


@pytest.mark.asyncio
async def test_source_resolver_zero_byte_indexed_file_returns_db_chunk_empty(db_session: Session) -> None:
    user, _, repo = _seed_user_and_repo(db_session)
    _add_file_with_chunks(db_session, repo.id, "src/__init__.py", [], with_chunks=False)

    resolver = SourceResolver(db_session)
    res = await resolver.read(repo.id, "src/__init__.py", user_id=user.id, allow_github_fallback=False)
    assert res.ok is True
    assert res.provenance == "db_chunk"
    assert res.status == "ok"
    assert res.content == ""
    assert res.total_file_lines == 0


@pytest.mark.asyncio
async def test_source_resolver_github_fallback_hit_and_partial_chunks(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user, _, repo = _seed_user_and_repo(db_session, name="app-repo")
    # File 1: metadata exists with 0 chunks
    _add_file_with_chunks(
        db_session,
        repo.id,
        "src/config.py",
        ["line1", "line2", "line3", "line4"],
        with_chunks=False,
    )
    # File 2: partial chunks covering only lines 1..2 of a 5-line file
    _add_file_with_chunks(
        db_session,
        repo.id,
        "src/partial.py",
        ["p1", "p2", "p3", "p4", "p5"],
        chunk_start=1,
        chunk_end=2,
        with_chunks=True,
    )

    remote_files = {
        "src/config.py": "cfg_1\ncfg_2\ncfg_3\ncfg_4\n",
        "src/partial.py": "p1\np2\np3\np4\np5\n",
        "src/unindexed.py": "u1\nu2\n",
    }

    async def _fake_get_file(self_client, owner, repo_name, path, *, ref=None):
        if path in remote_files:
            raw = remote_files[path].encode("utf-8")
            return {
                "type": "file",
                "content": base64.b64encode(raw).decode("ascii"),
                "encoding": "base64",
                "size": len(raw),
                "sha": "b" * 40,
            }
        raise GitHubAPIError("Not Found", status_code=404)

    monkeypatch.setattr(
        "app.integrations.github.source_service.GitHubClient.get_installation_token",
        AsyncMock(return_value="ghs_test_token"),
    )
    monkeypatch.setattr(
        "app.integrations.github.source_service.GitHubClient.get_branch",
        AsyncMock(return_value={"commit": {"sha": "a" * 40}}),
    )
    monkeypatch.setattr(
        "app.integrations.github.source_service.GitHubClient.get_file_content",
        _fake_get_file,
    )

    resolver = SourceResolver(db_session, cache=SourceRevisionCache())

    # 1. Missing chunks -> GitHub fallback
    res_cfg = await resolver.read(repo.id, "src/config.py", user_id=user.id, start_line=2, end_line=3)
    assert res_cfg.ok is True
    assert res_cfg.provenance == "github_fallback"
    assert res_cfg.status == "ok"
    assert res_cfg.content == "cfg_2\ncfg_3"
    assert res_cfg.total_file_lines == 4

    # 2. Uncovered span on partial file -> GitHub fallback
    res_partial = await resolver.read(repo.id, "src/partial.py", user_id=user.id, start_line=4, end_line=5)
    assert res_partial.ok is True
    assert res_partial.provenance == "github_fallback"
    assert res_partial.content == "p4\np5"

    # 3. File absent from DB -> GitHub fallback
    res_unindexed = await resolver.read(repo.id, "src/unindexed.py", user_id=user.id)
    assert res_unindexed.ok is True
    assert res_unindexed.provenance == "github_fallback"
    assert "u1\nu2" in (res_unindexed.content or "")

    # 4. Fallback disabled -> github_fallback_unavailable
    res_disabled = await resolver.read(
        repo.id,
        "src/config.py",
        user_id=user.id,
        allow_github_fallback=False,
    )
    assert res_disabled.ok is False
    assert res_disabled.status == "github_fallback_unavailable"
    assert res_disabled.provenance == "none"


@pytest.mark.asyncio
async def test_source_resolver_path_resolution_ambiguity_and_validation(db_session: Session) -> None:
    user, _, repo = _seed_user_and_repo(db_session, name="my-app")
    _add_file_with_chunks(db_session, repo.id, "services/a/handler.py", ["def a(): pass"])
    _add_file_with_chunks(db_session, repo.id, "services/b/handler.py", ["def b(): pass"])
    _add_file_with_chunks(db_session, repo.id, "services/unique_mod.py", ["x = 1"])

    resolver = SourceResolver(db_session)

    # Ambiguous suffix
    ambig = await resolver.read(repo.id, "handler.py", user_id=user.id)
    assert ambig.ok is False
    assert ambig.status == "ambiguous_path"
    assert ambig.ambiguity_candidates == ["services/a/handler.py", "services/b/handler.py"]

    # Unique suffix
    uniq = await resolver.read(repo.id, "unique_mod.py", user_id=user.id)
    assert uniq.ok is True
    assert uniq.file_path == "services/unique_mod.py"

    # Repo-name prefix normalization
    prefixed = await resolver.read(repo.id, "my-app/services/unique_mod.py", user_id=user.id)
    assert prefixed.ok is True
    assert prefixed.file_path == "services/unique_mod.py"

    # Invalid paths
    for bad in ("../secret.py", "/etc/passwd", "a\\b.py", "foo\x00bar.py"):
        inv = await resolver.read(repo.id, bad, user_id=user.id)
        assert inv.ok is False
        assert inv.status == "invalid_path"

    # Invalid ranges
    inv_range = await resolver.read(repo.id, "services/unique_mod.py", user_id=user.id, start_line=10, end_line=5)
    assert inv_range.ok is False
    assert inv_range.status == "invalid_range"

    # Out of bounds
    oob = await resolver.read(repo.id, "services/unique_mod.py", user_id=user.id, start_line=50, end_line=60)
    assert oob.ok is False
    assert oob.status == "line_range_out_of_bounds"
    assert oob.total_file_lines == 1


@pytest.mark.asyncio
async def test_source_resolver_error_classifications_and_cross_user_denial(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, _, repo = _seed_user_and_repo(db_session)
    file_row = _add_file_with_chunks(db_session, repo.id, "src/app.py", ["print(1)"])

    other_user = User(
        id=uuid4(),
        github_id=f"gh-{uuid4().hex[:8]}",
        login=f"other-{uuid4().hex[:6]}",
        email="other@example.com",
    )
    db_session.add(other_user)
    db_session.commit()

    resolver = SourceResolver(db_session, cache=SourceRevisionCache())

    # Cross-user denial & missing user_id fail closed
    denied_none = await resolver.read(repo.id, "src/app.py", user_id=None)
    assert denied_none.ok is False
    assert denied_none.status == "unauthorized"

    denied_other = await resolver.read(repo.id, "src/app.py", user_id=other_user.id)
    assert denied_other.ok is False
    assert denied_other.status == "unauthorized"

    denied_by_id = await resolver.read_by_file_id(repo.id, file_row.id, user_id=other_user.id)
    assert denied_by_id.ok is False
    assert denied_by_id.status == "unauthorized"

    # Binary file from GitHub
    binary_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"

    async def _fake_binary(self_client, owner_name, repo_name, path, *, ref=None):
        if path == "assets/logo.png":
            return {
                "type": "file",
                "content": base64.b64encode(binary_bytes).decode("ascii"),
                "encoding": "base64",
                "size": len(binary_bytes),
                "sha": "e" * 40,
            }
        raise GitHubAPIError("Not Found", status_code=404)

    monkeypatch.setattr(
        "app.integrations.github.source_service.GitHubClient.get_installation_token",
        AsyncMock(return_value="ghs_test_token"),
    )
    monkeypatch.setattr(
        "app.integrations.github.source_service.GitHubClient.get_file_content",
        _fake_binary,
    )

    res_bin = await resolver.read(repo.id, "assets/logo.png", user_id=owner.id)
    assert res_bin.ok is False
    assert res_bin.status == "binary_file"
    assert res_bin.is_binary is True

    # 404 file_not_found
    res_404 = await resolver.read(repo.id, "missing/file.py", user_id=owner.id)
    assert res_404.ok is False
    assert res_404.status == "file_not_found"

    # GitHub auth failure
    monkeypatch.setattr(
        "app.integrations.github.source_service.GitHubClient.get_installation_token",
        AsyncMock(side_effect=GitHubAPIError("Bad credentials", status_code=401)),
    )
    res_auth = await resolver.read(repo.id, "missing/file.py", user_id=owner.id)
    assert res_auth.ok is False
    assert res_auth.status == "github_auth_failed"


@pytest.mark.asyncio
async def test_source_resolver_timeout_and_cancelled_thread_session_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SYNC-018: wait_for cancellation must never touch or corrupt the request-scoped Postgres Session."""
    repo_id = uuid4()
    user_id = uuid4()

    # Simulate a real non-mock request-scoped synchronous PostgreSQL Session
    request_session_calls = 0

    class _FakePostgresSession:
        _is_mock_db = False
        bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def execute(self, *args, **kwargs):
            nonlocal request_session_calls
            request_session_calls += 1
            raise AssertionError("Request-scoped Postgres Session must not be used inside to_thread!")

    request_session = _FakePostgresSession()

    # Fake isolated SessionLocal() factory that blocks on the first query and succeeds on the second
    first_call_started = threading.Event()
    release_first_call = threading.Event()
    isolated_sessions_created = 0
    isolated_sessions_closed = 0

    fake_repo = SimpleNamespace(
        id=repo_id,
        user_id=user_id,
        name="pg-repo",
        default_branch="main",
        last_indexed_commit_sha="a" * 40,
    )

    class _IsolatedSession:
        def __init__(self, idx: int) -> None:
            self._idx = idx
            self.closed = False

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            nonlocal isolated_sessions_closed
            self.closed = True
            isolated_sessions_closed += 1

        def execute(self, stmt):
            if self._idx == 1:
                first_call_started.set()
                release_first_call.wait(timeout=2.0)
            res = MagicMock()
            res.scalars.return_value.first.return_value = fake_repo
            res.scalars.return_value.all.return_value = [fake_repo]
            res.scalar_one_or_none.return_value = fake_repo
            return res

        def expunge_all(self):
            return None

    def _fake_session_local():
        nonlocal isolated_sessions_created
        isolated_sessions_created += 1
        return _IsolatedSession(isolated_sessions_created)

    monkeypatch.setattr("ai.agent.db.SessionLocal", _fake_session_local)
    monkeypatch.setattr("app.services.source_resolver.SessionLocal", _fake_session_local)

    # 1. Slow run_db_query gets cancelled by wait_for -> request_session is untouched
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(run_db_query(request_session, "SELECT 1", scalar_one=True), timeout=0.05)
    assert first_call_started.is_set()

    # 2. Immediate subsequent query succeeds cleanly on a fresh isolated session
    out = await run_db_query(request_session, "SELECT 2", scalar_one=True)
    assert out is fake_repo
    assert request_session_calls == 0

    # 3. Also verify SourceResolver.read timeout_seconds triggers cleanly
    slow_gh = MagicMock()

    async def _slow_gh_read(*args, **kwargs):
        await asyncio.sleep(0.5)
        raise AssertionError("Should have timed out")

    slow_gh.get_file_content = _slow_gh_read

    release_first_call.set()
    # Allow first thread to finish its __exit__
    await asyncio.sleep(0.05)

    resolver = SourceResolver(request_session, github_source_service=slow_gh)
    # Patch resolve_path_metadata to return no DB file so it enters slow GitHub fallback
    monkeypatch.setattr(
        resolver,
        "resolve_path_metadata",
        AsyncMock(return_value=SimpleNamespace(file_record=None, repo_record=fake_repo, is_ambiguous=False)),
    )
    timed_out = await resolver.read(
        repo_id,
        "src/slow.py",
        user_id=user_id,
        timeout_seconds=0.05,
    )
    assert timed_out.ok is False
    assert timed_out.status == "timeout"
    assert request_session_calls == 0
    assert isolated_sessions_closed >= 2


def test_explorer_endpoint_uses_source_resolver_and_repository_readiness(
    client: TestClient,
    db_session: Session,
    test_user: User,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installation = GitHubInstallation(
        id=uuid4(),
        user_id=test_user.id,
        installation_id="inst-exp-1",
        account_login=test_user.login,
        permissions={"contents": "read"},
    )
    db_session.add(installation)
    db_session.flush()

    repo = Repository(
        id=uuid4(),
        user_id=test_user.id,
        installation_id=installation.id,
        github_repo_id="gh-exp-1",
        owner=test_user.login,
        name="explorer-repo",
        default_branch="main",
        sync_status=SyncStatus.SYNCED,
        file_count=2,
        chunk_count=0,
        last_indexed_commit_sha="f" * 40,
    )
    db_session.add(repo)
    db_session.commit()

    # 1. RepositoryResponse exposes SYNC-005 index_status=EMPTY for SYNCED with 0 chunks
    repo_resp = client.get(f"/api/v1/repositories/{repo.id}", headers=auth_headers)
    assert repo_resp.status_code == 200
    body = repo_resp.json()
    assert body["sync_status"] == "SYNCED"
    assert body["index_status"] == "EMPTY"
    assert "0 persisted code chunks" in (body["index_readiness_reason"] or "")

    list_resp = client.get("/api/v1/repositories", headers=auth_headers)
    assert list_resp.status_code == 200
    assert list_resp.json()[0]["index_status"] == "EMPTY"

    # 2. Explorer file content: DB chunk hit
    f_db = _add_file_with_chunks(db_session, repo.id, "src/in_db.py", ["def ok():", "    return 42"])
    res_db = client.get(f"/api/v1/repositories/{repo.id}/files/{f_db.id}/content", headers=auth_headers)
    assert res_db.status_code == 200
    assert res_db.headers.get("x-source-provenance") == "db_chunk"
    assert res_db.headers.get("x-source-status") == "ok"
    assert "def ok():" in res_db.json()["content"]

    # 3. Explorer file content: chunkless file falls back via SourceResolver to GitHub
    f_gh = _add_file_with_chunks(
        db_session,
        repo.id,
        "src/fallback_only.py",
        ["print('from github')"],
        with_chunks=False,
    )
    payload = b"print('from github')\n"
    monkeypatch.setattr(
        "app.integrations.github.source_service.GitHubClient.get_installation_token",
        AsyncMock(return_value="ghs_exp_token"),
    )
    monkeypatch.setattr(
        "app.integrations.github.source_service.GitHubClient.get_file_content",
        AsyncMock(
            return_value={
                "type": "file",
                "content": base64.b64encode(payload).decode("ascii"),
                "encoding": "base64",
                "size": len(payload),
                "sha": "c" * 40,
            }
        ),
    )
    res_gh = client.get(f"/api/v1/repositories/{repo.id}/files/{f_gh.id}/content", headers=auth_headers)
    assert res_gh.status_code == 200
    assert res_gh.headers.get("x-source-provenance") == "github_fallback"
    assert "print('from github')" in res_gh.json()["content"]

    # 4. Explorer file content: uncached chunkless file with GitHub failure surfaces explicit error (not silent empty 200)
    f_gh_fail = _add_file_with_chunks(
        db_session,
        repo.id,
        "src/uncached_fail.py",
        ["print('never cached')"],
        with_chunks=False,
    )
    monkeypatch.setattr(
        "app.integrations.github.source_service.GitHubClient.get_file_content",
        AsyncMock(side_effect=GitHubAPIError("Upstream down", status_code=502, retryable=True)),
    )
    res_err = client.get(f"/api/v1/repositories/{repo.id}/files/{f_gh_fail.id}/content", headers=auth_headers)
    assert res_err.status_code == 502
    assert "github_retrieval_failed" in res_err.json()["error"]["message"]

    # 5. Cross-user access denied
    other_user = User(
        id=uuid4(),
        github_id=f"gh-{uuid4().hex[:8]}",
        login=f"intruder-{uuid4().hex[:6]}",
        email="intruder@example.com",
    )
    db_session.add(other_user)
    db_session.commit()
    other_token, _ = create_access_token(str(other_user.id))
    res_denied = client.get(
        f"/api/v1/repositories/{repo.id}/files/{f_db.id}/content",
        headers={"Authorization": f"Bearer {other_token}"},
    )
    assert res_denied.status_code == 404


@pytest.mark.asyncio
async def test_partial_and_gapped_chunks_fall_back_to_github_and_installation_404_is_auth_failed(
    db_session: Session,
    test_user: User,
) -> None:
    from types import SimpleNamespace
    from app.core.errors import APIError, ErrorCode
    from app.models.code_chunk import CodeChunk
    from app.models.repository_file import RepositoryFile
    from app.services.source_resolver import SourceResolver

    inst = GitHubInstallation(
        id=uuid4(),
        user_id=test_user.id,
        installation_id="inst-partial-1",
        account_login=test_user.login,
        permissions={"contents": "read"},
    )
    db_session.add(inst)
    db_session.flush()

    repo = Repository(
        id=uuid4(),
        user_id=test_user.id,
        installation_id=inst.id,
        github_repo_id="gh-partial-1",
        owner=test_user.login,
        name="partial-chunk-repo",
        default_branch="main",
        sync_status=SyncStatus.SYNCED,
        last_indexed_commit_sha="b" * 40,
    )
    db_session.add(repo)
    db_session.flush()

    vec = [1.0 / (768 ** 0.5)] * 768

    # 1. File with 5 lines on disk, only lines 1-2 persisted as chunks
    partial_file = RepositoryFile(
        id=uuid4(),
        repository_id=repo.id,
        path="src/partial_only.py",
        language="python",
        size_bytes=80,
        line_count=5,
        content_hash="partial-hash-1",
    )
    db_session.add(partial_file)
    db_session.flush()
    db_session.add(
        CodeChunk(
            id=uuid4(),
            repository_id=repo.id,
            file_id=partial_file.id,
            content="line1 = 1\nline2 = 2",
            token_count=6,
            embedding=vec,
            start_line=1,
            end_line=2,
            content_hash="partial-chunk-1",
        )
    )

    # 2. File with a 7-line gap between chunks [1..2] and [10..12]
    gapped_file = RepositoryFile(
        id=uuid4(),
        repository_id=repo.id,
        path="src/gapped_only.py",
        language="python",
        size_bytes=160,
        line_count=12,
        content_hash="gapped-hash-1",
    )
    db_session.add(gapped_file)
    db_session.flush()
    db_session.add_all(
        [
            CodeChunk(
                id=uuid4(),
                repository_id=repo.id,
                file_id=gapped_file.id,
                content="def a():\n    return 1",
                token_count=6,
                embedding=vec,
                start_line=1,
                end_line=2,
                content_hash="gap-chunk-1",
            ),
            CodeChunk(
                id=uuid4(),
                repository_id=repo.id,
                file_id=gapped_file.id,
                content="def b():\n    return 2\n    # end",
                token_count=8,
                embedding=vec,
                start_line=10,
                end_line=12,
                content_hash="gap-chunk-2",
            ),
        ]
    )

    # 3. File with normal PEP-8 2-blank-line spacing between [1..2] and [5..6]
    pep8_file = RepositoryFile(
        id=uuid4(),
        repository_id=repo.id,
        path="src/pep8_ok.py",
        language="python",
        size_bytes=60,
        line_count=6,
        content_hash="pep8-hash-1",
    )
    db_session.add(pep8_file)
    db_session.flush()
    db_session.add_all(
        [
            CodeChunk(
                id=uuid4(),
                repository_id=repo.id,
                file_id=pep8_file.id,
                content="def one():\n    return 1",
                token_count=5,
                embedding=vec,
                start_line=1,
                end_line=2,
                content_hash="pep8-chunk-1",
            ),
            CodeChunk(
                id=uuid4(),
                repository_id=repo.id,
                file_id=pep8_file.id,
                content="def two():\n    return 2",
                token_count=5,
                embedding=vec,
                start_line=5,
                end_line=6,
                content_hash="pep8-chunk-2",
            ),
        ]
    )
    db_session.commit()

    full_5_lines = "line1 = 1\nline2 = 2\nline3 = 3\nline4 = 4\nline5 = 5"
    full_12_lines = "\n".join(f"line_{i} = {i}" for i in range(1, 13))

    async def _fake_get_file_content(*, repository_id, user_id, request):
        if request.path == "src/partial_only.py":
            return SimpleNamespace(
                content=full_5_lines,
                path=request.path,
                sha="b" * 40,
                commit_sha="b" * 40,
                ref=request.ref,
                is_binary=False,
                language="python",
                from_cache=False,
            )
        if request.path == "src/gapped_only.py":
            return SimpleNamespace(
                content=full_12_lines,
                path=request.path,
                sha="b" * 40,
                commit_sha="b" * 40,
                ref=request.ref,
                is_binary=False,
                language="python",
                from_cache=False,
            )
        if request.path == "src/missing_inst.py":
            raise APIError(404, ErrorCode.NOT_FOUND, "GitHub App installation not found.")
        raise AssertionError(f"Unexpected GitHub fallback for {request.path}")

    gh_service = SimpleNamespace(get_file_content=AsyncMock(side_effect=_fake_get_file_content))
    resolver = SourceResolver(db_session, github_source_service=gh_service)

    # Full-file read on partial chunks must fall back to GitHub
    full_partial = await resolver.read(repo.id, "src/partial_only.py", user_id=test_user.id)
    assert full_partial.ok is True
    assert full_partial.provenance == "github_fallback"
    assert "line5 = 5" in full_partial.content

    # Range extending beyond covered tail [1..5] must fall back to GitHub
    span_partial = await resolver.read(repo.id, "src/partial_only.py", start_line=1, end_line=5, user_id=test_user.id)
    assert span_partial.ok is True
    assert span_partial.provenance == "github_fallback"
    assert "line4 = 4" in span_partial.content

    # Range [1..2] strictly covered by DB chunk can stay on db_chunk
    covered_head = await resolver.read(repo.id, "src/partial_only.py", start_line=1, end_line=2, user_id=test_user.id)
    assert covered_head.ok is True
    assert covered_head.provenance == "db_chunk"

    # Range [1..12] spanning 7-line missing gap must fall back to GitHub
    gapped_read = await resolver.read(repo.id, "src/gapped_only.py", start_line=1, end_line=12, user_id=test_user.id)
    assert gapped_read.ok is True
    assert gapped_read.provenance == "github_fallback"
    assert "line_6 = 6" in gapped_read.content

    # PEP-8 2-blank-line file stays fast on db_chunk
    pep8_read = await resolver.read(repo.id, "src/pep8_ok.py", user_id=test_user.id)
    assert pep8_read.ok is True
    assert pep8_read.provenance == "db_chunk"

    # 404 "GitHub App installation not found." must map to github_auth_failed, not file_not_found
    auth_err = await resolver.read(repo.id, "src/missing_inst.py", user_id=test_user.id)
    assert auth_err.ok is False
    assert auth_err.status == "github_auth_failed"
