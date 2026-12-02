"""Phase 9 regression tests for SYNC-010, no-evidence precedence, tool failures, and grounding."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from ai.agent.budget import AgentBudget
from ai.agent.orchestrator import AgentOrchestrator
from ai.agent.schemas import AgentToolContext
from ai.agent.tool_executor import ToolExecutor
from ai.agent.tool_registry import ToolRegistry
from ai.agent.tools.get_symbol import run_get_symbol
from ai.agent.tools.read_file_range import run_read_file_range
from ai.llm.schemas import LLMToolCall, LLMToolResponse
from ai.pipeline import RAGPipeline
from ai.retrieval.base import CodeChunk
from ai.schemas.grounding import GroundingValidator
from ai.schemas.output import RepositoryAnswer, SourceReference
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.user import User
from app.services.index_readiness import IndexReadiness, IndexReadinessReport
from app.services.source_resolver import SourceResolutionResult


def _make_readiness(status: IndexReadiness, *, chunk_count: int = 0, file_count: int = 1) -> IndexReadinessReport:
    return IndexReadinessReport(
        status=status,
        is_ready=status == IndexReadiness.READY,
        has_any_chunks=chunk_count > 0,
        file_count=file_count,
        chunk_count=chunk_count,
        files_with_chunks_count=file_count if chunk_count > 0 else 0,
        reason="",
    )


def _make_pipeline() -> RAGPipeline:
    retriever = MagicMock()
    retriever.retrieve = AsyncMock(return_value=[])
    llm = MagicMock()
    llm.generate = AsyncMock()
    return RAGPipeline(retriever=retriever, llm_gateway=llm, db_session=MagicMock())


ALL_TOOL_FAILURE_STATUSES = [
    "file_not_found",
    "ambiguous_path",
    "line_range_out_of_bounds",
    "binary_file",
    "retrieval_error",
    "timeout",
    "github_auth_failed",
    "github_fallback_unavailable",
    "github_retrieval_failed",
    "chunks_missing",
    "symbol_not_found",
]

ALL_READINESS_STATES = [
    IndexReadiness.EMPTY,
    IndexReadiness.PARTIAL,
    IndexReadiness.NOT_INDEXED,
    IndexReadiness.FAILED,
    IndexReadiness.READY,
]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_status", ALL_TOOL_FAILURE_STATUSES)
@pytest.mark.parametrize("readiness_state", ALL_READINESS_STATES)
async def test_no_evidence_evaluates_every_tool_failure_before_generic_readiness(
    failure_status: str,
    readiness_state: IndexReadiness,
) -> None:
    """Real tool failures must NEVER be masked behind 'Repository indexing is incomplete'."""
    pipeline = _make_pipeline()
    repo_uuid = uuid4()
    report = _make_readiness(
        readiness_state,
        chunk_count=0 if readiness_state != IndexReadiness.READY else 5,
        file_count=0 if readiness_state == IndexReadiness.EMPTY else 3,
    )

    with patch.object(
        pipeline,
        "_inspect_repository_indexing_state",
        new=AsyncMock(
            return_value={
                "sync_status": "FAILED" if readiness_state == IndexReadiness.FAILED else readiness_state.value,
                "last_sync_error": "Worker error" if readiness_state == IndexReadiness.FAILED else None,
                "chunk_count": report.chunk_count,
                "file_count": report.file_count,
                "readiness": report,
            }
        ),
    ):
        ans = await pipeline._build_no_evidence_answer(
            repo_uuid=repo_uuid,
            related_files=["main_win.py", "src/utils.py"],
            agent_metadata={},
            tool_failures=[
                {
                    "tool": "read_file_range",
                    "status": failure_status,
                    "error": f"Simulated failure ({failure_status}) for main.py",
                    "arguments": {"file_path": "main.py"},
                }
            ],
        )

    assert "Repository indexing is incomplete" not in ans.answer
    assert ans.agent_metadata is not None
    assert failure_status in ans.agent_metadata.get("tool_failure_statuses", [])

    if failure_status == "timeout":
        assert ans.status == "timeout"
        assert ans.agent_metadata["retrieval_status"] == "timeout"
    elif failure_status in (
        "file_not_found",
        "ambiguous_path",
        "line_range_out_of_bounds",
        "binary_file",
        "symbol_not_found",
    ):
        assert ans.status == "no_match"
        assert ans.agent_metadata["retrieval_status"] == failure_status
    elif failure_status == "chunks_missing":
        assert ans.status == "index_not_ready"
        assert "chunks are missing" in ans.answer.lower()
    elif failure_status in ("github_auth_failed", "github_fallback_unavailable", "github_retrieval_failed"):
        assert "github fallback" in ans.answer.lower()
    else:
        assert ans.status == "retrieval_degraded"
        assert ans.agent_metadata["retrieval_status"] == "retrieval_degraded"


@pytest.mark.asyncio
async def test_file_not_found_suggests_only_verified_close_matches_from_related_files() -> None:
    """file_not_found suggests close matches strictly from related_files and never invents filenames."""
    pipeline = _make_pipeline()
    repo_uuid = uuid4()
    report = _make_readiness(IndexReadiness.READY, chunk_count=10, file_count=4)

    with patch.object(
        pipeline,
        "_inspect_repository_indexing_state",
        new=AsyncMock(
            return_value={
                "sync_status": "SYNCED",
                "last_sync_error": None,
                "chunk_count": 10,
                "file_count": 4,
                "readiness": report,
            }
        ),
    ):
        ans_with_match = await pipeline._build_no_evidence_answer(
            repo_uuid=repo_uuid,
            related_files=["main_win.py", "src/service.py", "README.md"],
            agent_metadata={},
            tool_failures=[
                {
                    "tool": "read_file_range",
                    "status": "file_not_found",
                    "error": "File 'main.py' was not found",
                    "arguments": {"file_path": "main.py"},
                }
            ],
        )

        ans_no_match = await pipeline._build_no_evidence_answer(
            repo_uuid=repo_uuid,
            related_files=["src/billing.py", "tests/test_billing.py"],
            agent_metadata={},
            tool_failures=[
                {
                    "tool": "read_file_range",
                    "status": "file_not_found",
                    "error": "File 'totally_nonexistent_xyz.py' was not found",
                    "arguments": {"file_path": "totally_nonexistent_xyz.py"},
                }
            ],
        )

    assert "main_win.py" in ans_with_match.answer
    assert ans_with_match.agent_metadata is not None
    assert "main_win.py" in ans_with_match.agent_metadata.get("suggested_files", [])

    assert "suggested_files" not in (ans_no_match.agent_metadata or {})
    assert "Verified similar file(s)" not in ans_no_match.answer


@pytest.mark.asyncio
async def test_tool_executor_returns_structured_timeout_status() -> None:
    """ToolExecutor catches per-tool timeout and emits structured status='timeout'."""

    async def _slow_handler(call_id: str, arguments: dict, context: AgentToolContext):
        await asyncio.sleep(0.2)
        return SimpleNamespace(call_id=call_id, tool_name="slow_lookup", result={"status": "ok"}, is_error=False)

    registry = ToolRegistry()
    registry.register(
        "slow_lookup",
        "Sleeps past timeout",
        {"type": "object", "properties": {"file_path": {"type": "string"}}},
        _slow_handler,
    )
    executor = ToolExecutor(registry=registry, default_timeout_seconds=0.01)
    result = await executor.execute(
        LLMToolCall(id="call_timeout_1", name="slow_lookup", arguments={"file_path": "main.py"}),
        AgentToolContext(repository_id=uuid4(), db_session=None, user_id=uuid4()),
    )
    assert result.is_error is True
    assert isinstance(result.result, dict)
    assert result.result["status"] == "timeout"


@pytest.mark.asyncio
async def test_read_file_range_and_get_symbol_surface_provenance_and_structured_errors(
    db_session: Session,
    test_user: User,
) -> None:
    """run_read_file_range and run_get_symbol return status='ok' + source_provenance and preserve error statuses."""
    installation = GitHubInstallation(
        id=uuid4(),
        user_id=test_user.id,
        installation_id=f"inst_{uuid4().hex[:8]}",
        account_login=test_user.login,
        permissions={"contents": "read"},
    )
    db_session.add(installation)
    db_session.flush()
    repo = Repository(
        id=uuid4(),
        user_id=test_user.id,
        installation_id=installation.id,
        github_repo_id=f"repo_{uuid4().hex[:8]}",
        owner=test_user.login,
        name=f"tool-res-{uuid4().hex[:6]}",
        default_branch="main",
        sync_status=SyncStatus.NOT_SYNCED,
    )
    db_session.add(repo)
    db_session.commit()

    ctx = AgentToolContext(repository_id=repo.id, db_session=db_session, user_id=test_user.id)

    fb_ok = SourceResolutionResult(
        ok=True,
        repository_id=repo.id,
        file_path="main_win.py",
        content="def boot():\n    return 42\n",
        start_line=1,
        end_line=2,
        total_file_lines=2,
        provenance="github_fallback",
        status="ok",
    )
    with patch("ai.agent.tools.read_file_range.fetch_github_fallback", new=AsyncMock(return_value=fb_ok)):
        tool_res = await run_read_file_range(
            "call_r1",
            {"file_path": "main_win.py", "start_line": 1, "end_line": 2},
            ctx,
        )
    assert tool_res.is_error is False
    assert tool_res.result["status"] == "ok"
    assert tool_res.result["source_provenance"] == "github_fallback"
    assert tool_res.result["total_file_lines"] == 2

    fb_err = SourceResolutionResult(
        ok=False,
        repository_id=repo.id,
        file_path="secret.py",
        provenance="none",
        status="github_auth_failed",
        error_message="GitHub installation token rejected (403).",
    )
    with patch("ai.agent.tools.get_symbol.fetch_github_fallback", new=AsyncMock(return_value=fb_err)):
        sym_res = await run_get_symbol(
            "call_s1",
            {"file_path": "secret.py", "symbol_name": "run"},
            ctx,
        )
    assert sym_res.is_error is True
    assert sym_res.result["status"] == "github_auth_failed"


@pytest.mark.asyncio
async def test_agent_orchestrator_records_grounding_metadata_and_source_provenance(
    db_session: Session,
    test_user: User,
) -> None:
    """AgentOrchestrator populates evidence_files, evidence_spans, evidence_sources, and tool_summary status."""
    installation = GitHubInstallation(
        id=uuid4(),
        user_id=test_user.id,
        installation_id=f"inst_{uuid4().hex[:8]}",
        account_login=test_user.login,
        permissions={"contents": "read"},
    )
    db_session.add(installation)
    db_session.flush()
    repo = Repository(
        id=uuid4(),
        user_id=test_user.id,
        installation_id=installation.id,
        github_repo_id=f"repo_{uuid4().hex[:8]}",
        owner=test_user.login,
        name=f"orch-res-{uuid4().hex[:6]}",
        default_branch="main",
        sync_status=SyncStatus.SYNCED,
        active_index_generation="gen_test",
        last_indexed_commit_sha="f" * 40,
        active_commit_sha="f" * 40,
    )
    db_session.add(repo)
    db_session.commit()

    class _FakeLLM:
        def __init__(self) -> None:
            self._calls = 0

        async def generate_with_tools(self, req):
            self._calls += 1
            if self._calls == 1:
                return LLMToolResponse(
                    content="",
                    tool_calls=[
                        LLMToolCall(
                            id="tc1",
                            name="read_file_range",
                            arguments={"file_path": "main_win.py", "start_line": 1, "end_line": 2},
                        )
                    ],
                    input_tokens=10,
                    output_tokens=10,
                    provider="fake",
                    model="fake-model",
                )
            return LLMToolResponse(
                content=json.dumps(
                    {
                        "answer": "Verified from main_win.py.",
                        "sources": [
                            {
                                "file": "main_win.py",
                                "start_line": 1,
                                "end_line": 2,
                                "snippet": "def boot():",
                            }
                        ],
                        "confidence": "high",
                    }
                ),
                tool_calls=[],
                input_tokens=10,
                output_tokens=15,
                provider="fake",
                model="fake-model",
            )

    fb_ok = SourceResolutionResult(
        ok=True,
        repository_id=repo.id,
        file_path="main_win.py",
        content="def boot():\n    return 42\n",
        start_line=1,
        end_line=2,
        total_file_lines=2,
        provenance="github_fallback",
        status="ok",
    )
    rag_mock = MagicMock()
    rag_mock._retrieve = AsyncMock(return_value=[])
    rag_mock.finalize_agent_chat = AsyncMock(
        side_effect=lambda **kwargs: RepositoryAnswer(
            answer="Grounded answer",
            sources=[],
            confidence="high",
            status="completed",
            agent_metadata=kwargs["agent_metadata"],
        )
    )

    with patch("ai.agent.tools.read_file_range.fetch_github_fallback", new=AsyncMock(return_value=fb_ok)):
        orch = AgentOrchestrator(llm_gateway=_FakeLLM(), rag_pipeline=rag_mock)
        out = await orch.run(
            question="Explain boot in main_win.py",
            repository_id=repo.id,
            db_session=db_session,
            user_id=test_user.id,
            budget=AgentBudget(max_rounds=3, max_tool_calls=4, max_model_calls=4),
        )

    assert out.agent_metadata is not None
    assert "main_win.py" in out.agent_metadata["evidence_files"]
    assert "github_fallback" in out.agent_metadata["evidence_sources"]
    assert out.agent_metadata["evidence_spans"][0]["source_provenance"] == "github_fallback"
    assert out.agent_metadata["tool_summary"][0]["status"] == "ok"


@pytest.mark.asyncio
async def test_grounding_validator_accepts_github_fallback_and_rejects_out_of_bounds_lines(
    db_session: Session,
    test_user: User,
) -> None:
    """GroundingValidator validates citations against github_fallback chunks using total_file_lines."""
    installation = GitHubInstallation(
        id=uuid4(),
        user_id=test_user.id,
        installation_id=f"inst_{uuid4().hex[:8]}",
        account_login=test_user.login,
        permissions={"contents": "read"},
    )
    db_session.add(installation)
    db_session.flush()
    repo = Repository(
        id=uuid4(),
        user_id=test_user.id,
        installation_id=installation.id,
        github_repo_id=f"repo_{uuid4().hex[:8]}",
        owner=test_user.login,
        name=f"grounding-fb-{uuid4().hex[:6]}",
        default_branch="main",
        sync_status=SyncStatus.NOT_SYNCED,
    )
    db_session.add(repo)
    db_session.commit()

    repo_id = repo.id
    validator = GroundingValidator(db_session)
    chunk = CodeChunk(
        id=uuid4(),
        repository_id=repo_id,
        file_id=uuid4(),
        symbol_id=None,
        content="def boot():\n    return 42\n",
        token_count=6,
        start_line=1,
        end_line=5,
        content_hash="abc123",
        score=1.0,
        file_path="main_win.py",
        metadata={"retrieval_source": "github_fallback", "total_file_lines": 5},
    )

    valid_answer = RepositoryAnswer(
        answer="Uses boot.",
        sources=[SourceReference(file="main_win.py", start_line=1, end_line=2, snippet="def boot():")],
        confidence="high",
        status="completed",
    )
    validated = await validator.validate_sources(valid_answer, repo_id, retrieved_chunks=[chunk])
    assert len(validated.sources) == 1

    oob_answer = RepositoryAnswer(
        answer="Hallucinated line 99.",
        sources=[SourceReference(file="main_win.py", start_line=90, end_line=99, snippet="fake")],
        confidence="high",
        status="completed",
    )
    stripped = await validator.validate_sources(oob_answer, repo_id, retrieved_chunks=[chunk])
    assert stripped.sources == []
