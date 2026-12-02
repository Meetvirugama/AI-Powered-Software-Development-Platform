"""Phase 9 regression tests for SYNC-010/012/019 AI consumer SourceResolver migration."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from ai.llm.schemas import LLMResponse
from ai.pipeline import RAGPipeline
from app.core.errors import APIError, ErrorCode
from app.main import app
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.models.user import User
from app.schemas.analysis import (
    AnalysisTarget,
    CodeReviewRequest,
    ExplainCodeRequest,
    ReviewTarget,
)
from app.services.code_review_orchestrator import resolve_review_target_and_build_context
from app.services.explanation_orchestrator import resolve_target_and_build_context_async
from app.services.source_resolver import SourceResolutionResult
from app.services.test_generation_orchestrator import detect_repository_test_framework_async


def _seed_chunkless_repo(
    db_session: Session,
    owner_user: User,
    *,
    file_paths: tuple[str, ...] = ("src/service.py",),
    sync_status: SyncStatus = SyncStatus.SYNCED,
) -> tuple[Repository, list[RepositoryFile]]:
    installation = GitHubInstallation(
        id=uuid4(),
        user_id=owner_user.id,
        installation_id=f"inst_{uuid4().hex[:8]}",
        account_login=owner_user.login,
        permissions={"contents": "read"},
    )
    db_session.add(installation)
    db_session.flush()

    repo = Repository(
        id=uuid4(),
        user_id=owner_user.id,
        installation_id=installation.id,
        github_repo_id=f"repo_{uuid4().hex[:8]}",
        owner=owner_user.login,
        name=f"consumer-repo-{uuid4().hex[:6]}",
        default_branch="main",
        sync_status=sync_status,
    )
    db_session.add(repo)
    db_session.flush()

    records: list[RepositoryFile] = []
    for fpath in file_paths:
        rec = RepositoryFile(
            id=uuid4(),
            repository_id=repo.id,
            path=fpath,
            language="python" if fpath.endswith(".py") else "text",
            size_bytes=256,
            line_count=10,
            content_hash=f"hash_{uuid4().hex[:8]}",
        )
        db_session.add(rec)
        records.append(rec)

    db_session.commit()
    db_session.refresh(repo)
    for rec in records:
        db_session.refresh(rec)
    return repo, records


def test_chat_endpoint_forwards_user_id_to_rag_pipeline_and_preserves_unspec_async_mock(
    client: TestClient,
    db_session: Session,
    test_user: User,
    auth_headers: dict[str, str],
) -> None:
    """chat.py forwards user_id to pipelines accepting it while keeping legacy unspec AsyncMock tests working."""
    repo, _ = _seed_chunkless_repo(db_session, test_user)
    captured_user_ids: list[str] = []

    class _UserAwarePipeline:
        is_ready = True

        async def chat(
            self,
            question: str,
            repository_id,
            history=None,
            *,
            memory=None,
            user_id=None,
        ):
            captured_user_ids.append(str(user_id))
            return {
                "answer": "Verified from repo.",
                "sources": [],
                "confidence": "medium",
                "status": "completed",
            }

    prev_pipeline = getattr(app.state, "rag_pipeline", None)
    app.state.rag_pipeline = _UserAwarePipeline()
    try:
        resp = client.post(
            f"/api/v1/repositories/{repo.id}/chat",
            json={"question": "How does src/service.py work?"},
            headers=auth_headers,
        )
    finally:
        app.state.rag_pipeline = prev_pipeline

    assert resp.status_code == 200, resp.text
    assert captured_user_ids == [str(test_user.id)]

    # Unspec'd AsyncMock without user_id signature must still succeed cleanly
    legacy_mock_pipeline = MagicMock()
    legacy_mock_pipeline.is_ready = True
    legacy_mock_pipeline.chat = AsyncMock(
        return_value={
            "answer": "Legacy mock ok.",
            "sources": [],
            "confidence": "low",
            "status": "no_match",
        }
    )
    app.state.rag_pipeline = legacy_mock_pipeline
    try:
        resp2 = client.post(
            f"/api/v1/repositories/{repo.id}/chat",
            json={"question": "Any details?"},
            headers=auth_headers,
        )
    finally:
        app.state.rag_pipeline = prev_pipeline

    assert resp2.status_code == 200, resp2.text
    assert "user_id" not in legacy_mock_pipeline.chat.await_args.kwargs


@pytest.mark.asyncio
async def test_normal_chat_falls_back_to_github_source_resolver_on_chunkless_repo(
    db_session: Session,
    test_user: User,
) -> None:
    """Normal Chat fails closed on NOT_SYNCED repos and uses pinned SourceResolver github_fallback when SYNCED."""
    unready_repo, _ = _seed_chunkless_repo(
        db_session,
        test_user,
        file_paths=("src/auth_helper.py",),
        sync_status=SyncStatus.NOT_SYNCED,
    )
    synced_repo, _ = _seed_chunkless_repo(
        db_session,
        test_user,
        file_paths=("src/auth_helper.py",),
        sync_status=SyncStatus.SYNCED,
    )
    synced_repo.active_index_generation = "gen_synced_1"
    synced_repo.last_indexed_commit_sha = "a" * 40
    db_session.commit()

    retriever = MagicMock()
    retriever.retrieve = AsyncMock(return_value=[])
    llm_gateway = MagicMock()
    llm_gateway.generate = AsyncMock(
        return_value=LLMResponse(
            content=json.dumps(
                {
                    "answer": "`verify_token` checks header presence in `src/auth_helper.py`.",
                    "sources": [
                        {
                            "file": "src/auth_helper.py",
                            "start_line": 1,
                            "end_line": 2,
                            "snippet": "def verify_token(tok):",
                        }
                    ],
                    "confidence": "high",
                }
            ),
            input_tokens=20,
            output_tokens=25,
            model="fake-model",
            provider="fake",
        )
    )

    fallback_res = SourceResolutionResult(
        ok=True,
        repository_id=synced_repo.id,
        file_path="src/auth_helper.py",
        content="def verify_token(tok):\n    return bool(tok)\n",
        start_line=1,
        end_line=2,
        total_file_lines=2,
        provenance="github_fallback",
        status="ok",
    )

    pipeline = RAGPipeline(retriever=retriever, llm_gateway=llm_gateway, db_session=db_session)
    with pytest.raises(APIError) as err_unready:
        await pipeline.chat(
            question="Explain verify_token in src/auth_helper.py",
            repository_id=unready_repo.id,
            history=[],
            user_id=test_user.id,
        )
    assert err_unready.value.code == ErrorCode.SERVICE_UNAVAILABLE
    assert err_unready.value.retryable is True
    assert llm_gateway.generate.await_count == 0

    with patch("app.services.source_resolver.SourceResolver.read", new=AsyncMock(return_value=fallback_res)) as read_mock:
        answer = await pipeline.chat(
            question="Explain verify_token in src/auth_helper.py",
            repository_id=synced_repo.id,
            history=[],
            user_id=test_user.id,
        )

    assert read_mock.await_args.kwargs.get("ref") == "a" * 40
    assert answer.status == "completed"
    assert len(answer.sources) == 1
    assert answer.sources[0].file == "src/auth_helper.py"
    assert pipeline.last_metrics.get("evidence_sources") == ["github_fallback"]


@pytest.mark.asyncio
async def test_explain_test_studio_and_review_succeed_via_github_fallback_and_enforce_user_ownership(
    db_session: Session,
    test_user: User,
) -> None:
    """Explain, Test Studio (incl. manifests), and Code Review work on chunkless repos via GitHub fallback and enforce ownership."""
    repo, _ = _seed_chunkless_repo(
        db_session,
        test_user,
        file_paths=("src/calculator.py", "pyproject.toml", "tests/conftest.py"),
    )

    files_map = {
        "src/calculator.py": "def multiply(a: int, b: int) -> int:\n    return a * b\n",
        "pyproject.toml": "[tool.pytest.ini_options]\ntestpaths = [\"tests\"]\n",
        "tests/conftest.py": "import pytest\n\n@pytest.fixture\ndef sample_num():\n    return 3\n",
    }

    async def _fake_get_file_content(*, repository_id, user_id, request, **_kwargs):
        file_path = request.path
        if file_path not in files_map:
            raise APIError(404, ErrorCode.FILE_NOT_FOUND, f"{file_path} not found")
        txt = files_map[file_path]
        return SimpleNamespace(
            path=file_path,
            content=txt,
            commit_sha="cafebabe1234",
            ref=getattr(request, "ref", None) or "main",
            language="python" if file_path.endswith(".py") else "text",
            is_binary=False,
            from_cache=False,
        )

    gh_service = SimpleNamespace(get_file_content=AsyncMock(side_effect=_fake_get_file_content))

    # 1. Explain target resolution via github_fallback
    explain_req = ExplainCodeRequest(target=AnalysisTarget(type="file", path="src/calculator.py"))
    explained = await resolve_target_and_build_context_async(
        repo.id,
        repo,
        explain_req,
        db_session,
        user_id=test_user.id,
        github_source_service=gh_service,
    )
    assert explained.source_provenance == "github_fallback"
    assert "def multiply" in explained.code_content

    # 2. Test Studio manifest & conftest fallback via SourceResolver
    detection, manifests, _ = await detect_repository_test_framework_async(
        repository_id=repo.id,
        target_path="src/calculator.py",
        requested_framework=None,
        db=db_session,
        user_id=test_user.id,
        preloaded_repo=repo,
        github_source_service=gh_service,
    )
    assert detection.framework == "pytest"
    assert "pyproject.toml" in manifests
    assert "tests/conftest.py" in manifests

    # 3. Code Review type="file" full-file context via github_fallback
    review_file_req = CodeReviewRequest(target=ReviewTarget(type="file", path="src/calculator.py"))
    reviewed_file = await resolve_review_target_and_build_context(
        repo.id,
        repo,
        review_file_req,
        test_user.id,
        db_session,
        app_state=SimpleNamespace(github_source_service=gh_service),
    )
    assert reviewed_file.source_provenance == "github_fallback"
    assert "def multiply" in reviewed_file.file_contents["src/calculator.py"]

    # 4. Ownership check: another user must be rejected with 404
    wrong_user_id = uuid4()
    with pytest.raises(APIError) as exc_info:
        await resolve_target_and_build_context_async(
            repo.id,
            repo,
            explain_req,
            db_session,
            user_id=wrong_user_id,
            github_source_service=gh_service,
        )
    assert exc_info.value.status_code == 404


def test_explain_test_studio_and_review_fail_closed_before_llm_when_source_unavailable(
    client: TestClient,
    db_session: Session,
    test_user: User,
    auth_headers: dict[str, str],
) -> None:
    """Real DB endpoints fail cleanly with 503/404/422 before calling LLM when DB chunks & GitHub fallback both fail."""
    repo, _ = _seed_chunkless_repo(db_session, test_user, file_paths=("src/missing_chunks.py",))

    explain_mock = AsyncMock(side_effect=AssertionError("Explain LLM must not run"))
    tests_mock = AsyncMock(side_effect=AssertionError("Test Studio LLM must not run"))
    review_mock = AsyncMock(side_effect=AssertionError("Code Review LLM must not run"))
    gh_unavailable = SimpleNamespace(
        get_file_content=AsyncMock(
            side_effect=APIError(
                503,
                ErrorCode.SERVICE_UNAVAILABLE,
                "GitHub fallback unreachable",
                retryable=True,
            )
        )
    )

    prev_exp = getattr(app.state, "explanation_service", None)
    prev_tst = getattr(app.state, "test_generation_service", None)
    prev_rev = getattr(app.state, "code_review_service", None)
    prev_gh = getattr(app.state, "github_source_service", None)

    app.state.explanation_service = SimpleNamespace(explain_code=explain_mock)
    app.state.test_generation_service = SimpleNamespace(generate_tests=tests_mock)
    app.state.code_review_service = SimpleNamespace(review=review_mock)
    app.state.github_source_service = gh_unavailable

    try:
        r_exp = client.post(
            f"/api/v1/repositories/{repo.id}/explain",
            json={"target": {"type": "file", "path": "src/missing_chunks.py"}},
            headers=auth_headers,
        )
        r_tst = client.post(
            f"/api/v1/repositories/{repo.id}/generate-tests",
            json={"target": {"type": "file", "path": "src/missing_chunks.py"}, "framework": "pytest"},
            headers=auth_headers,
        )
        r_rev = client.post(
            f"/api/v1/repositories/{repo.id}/review",
            json={"target": {"type": "file", "path": "src/missing_chunks.py"}},
            headers=auth_headers,
        )
    finally:
        app.state.explanation_service = prev_exp
        app.state.test_generation_service = prev_tst
        app.state.code_review_service = prev_rev
        app.state.github_source_service = prev_gh

    assert r_exp.status_code == 503
    assert r_tst.status_code == 503
    assert r_rev.status_code == 503
    explain_mock.assert_not_awaited()
    tests_mock.assert_not_awaited()
    review_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_mock_db_fast_path_preserved_in_explain_and_code_review() -> None:
    """Unit-test fast path (db=object()) continues to resolve cleanly without SQLAlchemy."""
    repo_stub = SimpleNamespace(id=uuid4(), default_branch="main", user_id=uuid4(), sync_status="SYNCED")
    explain_req = ExplainCodeRequest(target=AnalysisTarget(type="file", path="src/app.py"))
    exp_res = await resolve_target_and_build_context_async(repo_stub.id, repo_stub, explain_req, object())
    assert exp_res.target.path == "src/app.py"

    review_req = CodeReviewRequest(target=ReviewTarget(type="file", path="src/app.py"))
    rev_res = await resolve_review_target_and_build_context(
        repo_stub.id,
        repo_stub,
        review_req,
        repo_stub.user_id,
        object(),
    )
    assert rev_res.target.path == "src/app.py"


@pytest.mark.asyncio
async def test_explain_surfaces_503_when_github_auth_fails_for_chunkless_file_in_synced_repo(
    db_session: Session,
    test_user: User,
) -> None:
    from app.models.code_chunk import CodeChunk

    repo, existing_files = _seed_chunkless_repo(
        db_session,
        test_user,
        file_paths=("src/indexed.py", "src/unchunked_file.py"),
    )
    vec = [1.0 / (768 ** 0.5)] * 768
    db_session.add(
        CodeChunk(
            id=uuid4(),
            repository_id=repo.id,
            file_id=existing_files[0].id,
            content="def ok(): return 1",
            token_count=4,
            embedding=vec,
            start_line=1,
            end_line=1,
            content_hash="indexed-chunk-1",
        )
    )
    db_session.commit()

    gh_auth_fail = SimpleNamespace(
        get_file_content=AsyncMock(
            side_effect=APIError(404, ErrorCode.NOT_FOUND, "GitHub App installation not found.")
        )
    )
    req = ExplainCodeRequest(target=AnalysisTarget(type="file", path="src/unchunked_file.py"))
    with pytest.raises(APIError) as exc_info:
        await resolve_target_and_build_context_async(
            repo.id,
            repo,
            req,
            db_session,
            user_id=test_user.id,
            github_source_service=gh_auth_fail,
        )
    assert exc_info.value.status_code == 503
    assert "installation not found" in (exc_info.value.message or "").lower()


def test_bugs_endpoint_passes_language_and_change_mode_to_discovery_analyzers_run(
    client: TestClient,
    db_session: Session,
    test_user: User,
    auth_headers: dict[str, str],
) -> None:
    from app.models.code_chunk import CodeChunk

    repo, files = _seed_chunkless_repo(db_session, test_user, file_paths=("src/risky.py",))
    files[0].line_count = 2
    vec = [1.0 / (768 ** 0.5)] * 768
    db_session.add(
        CodeChunk(
            id=uuid4(),
            repository_id=repo.id,
            file_id=files[0].id,
            content="def compute(x):\n    return x + 1",
            token_count=8,
            embedding=vec,
            start_line=1,
            end_line=2,
            content_hash="risky-chunk-1",
        )
    )
    db_session.commit()

    resp = client.post(
        f"/api/v1/repositories/{repo.id}/detect-bugs",
        json={
            "target": {"type": "file", "path": "src/risky.py"},
            "include_ai": False,
            "scan_mode": "change",
            "changed_files": ["src/risky.py"],
        },
        headers=auth_headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "ChangeRiskAnalyzer" in (body.get("analyzers_run") or [])
