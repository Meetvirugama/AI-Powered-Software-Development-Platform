"""Stage 1 End-to-End Citation Grounding and Fail-Closed Regression Tests.

Covers Normal Chat (pipeline + HTTP endpoint), Agentic Chat (AgentOrchestrator
-> ToolExecutor -> RAGPipeline.finalize_agent_chat), tool-read evidence
integration, interval-overlap validation, fail-closed policy, and p95 latency.
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from ai.agent.orchestrator import AgentOrchestrator
from ai.agent.tool_executor import ToolExecutor
from ai.agent.tool_registry import create_default_registry
from ai.llm.schemas import LLMResponse, LLMToolCall, LLMToolResponse
from ai.pipeline import RAGPipeline
from ai.retrieval.base import CodeChunk
from ai.schemas.grounding import GroundingValidator
from ai.schemas.output import RepositoryAnswer, SourceReference
from app.core.database import get_db
from app.core.security import create_access_token
from app.integrations.github.client import GitHubAPIError
from app.main import app
from app.models.code_chunk import CodeChunk as DBCodeChunk
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile as DBRepoFile
from app.models.user import User


def _seed_repo_with_files(
    db_session: Session,
    *,
    files: dict[str, str],
    name: str = "grounding-repo",
    with_chunks: bool = True,
) -> tuple[User, Repository, dict[str, DBRepoFile]]:
    user = User(
        id=uuid4(),
        github_id=f"gh-{uuid4().hex[:8]}",
        login=f"user_{uuid4().hex[:6]}",
        email="grounding@example.com",
    )
    db_session.add(user)
    db_session.flush()

    inst = GitHubInstallation(
        id=uuid4(),
        user_id=user.id,
        installation_id=f"inst-{uuid4().hex[:6]}",
        account_login=user.login,
        permissions={"contents": "read"},
    )
    db_session.add(inst)
    db_session.flush()

    repo = Repository(
        id=uuid4(),
        user_id=user.id,
        installation_id=inst.id,
        github_repo_id=f"repo-{uuid4().hex[:8]}",
        owner=user.login,
        name=name,
        default_branch="main",
        language="Python",
        sync_status=SyncStatus.SYNCED,
        active_index_generation="gen_0",
        last_indexed_commit_sha="f" * 40,
        active_commit_sha="f" * 40,
    )
    db_session.add(repo)
    db_session.flush()

    file_rows: dict[str, DBRepoFile] = {}
    for rel_path, content in files.items():
        lines = content.splitlines()
        f_row = DBRepoFile(
            id=uuid4(),
            repository_id=repo.id,
            path=rel_path,
            language="Python",
            size_bytes=len(content.encode("utf-8")),
            line_count=len(lines),
            content_hash=f"hash_{uuid4().hex[:8]}",
        )
        db_session.add(f_row)
        db_session.flush()
        file_rows[rel_path] = f_row

        if with_chunks:
            db_session.add(
                DBCodeChunk(
                    id=uuid4(),
                    repository_id=repo.id,
                    file_id=f_row.id,
                    symbol_id=None,
                    content=content,
                    token_count=max(1, len(content.split())),
                    embedding=[0.0] * 768,
                    start_line=1,
                    end_line=max(1, len(lines)),
                    content_hash=f"ch_{uuid4().hex[:8]}",
                    chunk_metadata={"file_path": rel_path, "chunk_type": "block"},
                )
            )
    db_session.commit()
    return user, repo, file_rows


def _make_retrieved_chunk(repo_id, file_id, file_path: str, start_line: int, end_line: int, content: str) -> CodeChunk:
    return CodeChunk(
        id=uuid4(),
        repository_id=repo_id,
        file_id=file_id,
        symbol_id=None,
        content=content,
        token_count=max(1, len(content.split())),
        start_line=start_line,
        end_line=end_line,
        content_hash=f"ch_{uuid4().hex[:8]}",
        score=0.95,
        file_path=file_path,
    )


class _ScriptedAgentGateway:
    def __init__(self, tool_rounds: list[list[LLMToolCall]], final_payload: dict[str, Any]) -> None:
        self._tool_rounds = list(tool_rounds)
        self._final_payload = final_payload
        self.provider_name = "gemini"

    async def generate_with_tools(self, request: Any) -> LLMToolResponse:
        idx = getattr(self, "_round_idx", 0)
        self._round_idx = idx + 1
        if idx < len(self._tool_rounds):
            return LLMToolResponse(
                content="",
                tool_calls=self._tool_rounds[idx],
                model="gemini-3.8-flash",
                input_tokens=100,
                output_tokens=20,
                provider="gemini",
            )
        return LLMToolResponse(
            content="Investigation complete.",
            tool_calls=[],
            model="gemini-3.8-flash",
            input_tokens=120,
            output_tokens=25,
            provider="gemini",
        )

    async def generate(self, request: Any) -> LLMResponse:
        return LLMResponse(
            content=json.dumps(self._final_payload),
            model="gemini-3.8-flash",
            input_tokens=150,
            output_tokens=40,
            latency_ms=5.0,
            provider="gemini",
        )


def test_normal_chat_http_endpoint_rejects_in_file_span_spoof_and_fails_closed(
    client: TestClient,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Normal Chat route must discard prose and fail closed when citation lines were never retrieved."""
    from types import SimpleNamespace
    from app.core.config import get_settings

    monkeypatch.setenv("JWT_SECRET", "test-secret-for-grounding-regression")
    get_settings.cache_clear()
    monkeypatch.setattr("app.core.auth.get_redis", lambda: SimpleNamespace(exists=lambda _: 0))

    auth_lines = [f"def helper_{i}(): return {i}" for i in range(1, 81)]
    user, repo, file_rows = _seed_repo_with_files(
        db_session,
        files={"src/auth.py": "\n".join(auth_lines)},
    )
    retrieved = [
        _make_retrieved_chunk(
            repo.id,
            file_rows["src/auth.py"].id,
            "src/auth.py",
            1,
            15,
            "\n".join(auth_lines[:15]),
        )
    ]

    mock_retriever = AsyncMock()
    mock_retriever.retrieve.return_value = retrieved
    mock_llm = AsyncMock()
    mock_llm.provider_name = "gemini"
    mock_llm.generate.return_value = LLMResponse(
        content=json.dumps(
            {
                "answer": "helper_42 sets the signing key on lines 40-45.",
                "sources": [{"file": "src/auth.py", "start_line": 40, "end_line": 45}],
                "confidence": "high",
            }
        ),
        model="gemini-3.8-flash",
        input_tokens=100,
        output_tokens=30,
        latency_ms=4.0,
        provider="gemini",
    )

    pipeline = RAGPipeline(
        retriever=mock_retriever,
        llm_gateway=mock_llm,
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
    )
    token, _ = create_access_token(user.id)
    app.state.rag_pipeline = pipeline
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        resp = client.post(
            f"/api/v1/repositories/{repo.id}/chat",
            headers={"Authorization": f"Bearer {token}"},
            json={"question": "How does helper_42 work?", "history": []},
        )
    finally:
        app.dependency_overrides.clear()
        del app.state.rag_pipeline

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "no_match"
    assert body["confidence"] == "low"
    assert body["sources"] == []
    assert "helper_42" not in body["answer"]


@pytest.mark.asyncio
async def test_normal_chat_mixed_citations_keeps_only_span_grounded_citations(db_session: Session) -> None:
    auth_lines = [f"def fn_{i}(): return {i}" for i in range(1, 61)]
    _, repo, file_rows = _seed_repo_with_files(
        db_session,
        files={"src/auth.py": "\n".join(auth_lines)},
    )
    retrieved = [
        _make_retrieved_chunk(
            repo.id,
            file_rows["src/auth.py"].id,
            "src/auth.py",
            1,
            15,
            "\n".join(auth_lines[:15]),
        )
    ]

    mock_retriever = AsyncMock()
    mock_retriever.retrieve.return_value = retrieved
    mock_llm = AsyncMock()
    mock_llm.provider_name = "gemini"
    mock_llm.generate.return_value = LLMResponse(
        content=json.dumps(
            {
                "answer": "fn_5 is defined at lines 5-10 in src/auth.py.",
                "sources": [
                    {"file": "./src//auth.py", "start_line": 5, "end_line": 10},
                    {"file": "src/auth.py", "start_line": 40, "end_line": 50},
                ],
                "confidence": "high",
            }
        ),
        model="gemini-3.8-flash",
        input_tokens=100,
        output_tokens=30,
        latency_ms=4.0,
        provider="gemini",
    )

    pipeline = RAGPipeline(
        retriever=mock_retriever,
        llm_gateway=mock_llm,
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
    )
    ans = await pipeline.chat("Where is fn_5?", repo.id, [])

    assert ans.status == "completed"
    assert ans.confidence == "medium"
    assert len(ans.sources) == 1
    assert ans.sources[0].start_line == 5
    assert ans.sources[0].end_line == 10


@pytest.mark.asyncio
async def test_agentic_chat_combines_initial_retrieval_and_multiple_tool_reads_end_to_end(
    db_session: Session,
) -> None:
    routes_src = "\n".join(f"route_{i} = '/v1/r{i}'" for i in range(1, 21))
    auth_src = "\n".join(f"auth_line_{i} = {i}" for i in range(1, 81))
    user, repo, file_rows = _seed_repo_with_files(
        db_session,
        files={"src/routes.py": routes_src, "src/auth.py": auth_src},
    )

    initial_chunk = _make_retrieved_chunk(
        repo.id,
        file_rows["src/routes.py"].id,
        "src/routes.py",
        1,
        15,
        "\n".join(routes_src.splitlines()[:15]),
    )
    mock_retriever = AsyncMock()
    mock_retriever.retrieve.return_value = [initial_chunk]

    gateway = _ScriptedAgentGateway(
        tool_rounds=[
            [
                LLMToolCall(
                    id="c_read1",
                    name="read_file_range",
                    arguments={"file_path": "src/auth.py", "start_line": 1, "end_line": 15},
                ),
                LLMToolCall(
                    id="c_read2",
                    name="read_file_range",
                    arguments={"file_path": "src/auth.py", "start_line": 50, "end_line": 70},
                ),
            ]
        ],
        final_payload={
            "answer": "Routes dispatch to auth helpers in src/routes.py and src/auth.py.",
            "sources": [
                {"file": "src/routes.py", "start_line": 3, "end_line": 10},
                {"file": "src/auth.py", "start_line": 55, "end_line": 65},
                {"file": "src/auth.py", "start_line": 25, "end_line": 35},  # gap between tool reads
            ],
            "confidence": "high",
        },
    )

    registry = create_default_registry()
    rag = RAGPipeline(
        retriever=mock_retriever,
        llm_gateway=gateway,  # type: ignore[arg-type]
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
    )
    orchestrator = AgentOrchestrator(
        llm_gateway=gateway,  # type: ignore[arg-type]
        tool_registry=registry,
        tool_executor=ToolExecutor(registry),
        rag_pipeline=rag,
    )

    ans = await orchestrator.run(
        question="How do routes authenticate?",
        repository_id=repo.id,
        user_id=user.id,
        db_session=db_session,
    )

    assert ans.status == "completed"
    assert ans.confidence == "medium"
    assert [(s.file, s.start_line, s.end_line) for s in ans.sources] == [
        ("src/routes.py", 3, 10),
        ("src/auth.py", 55, 65),
    ]


@pytest.mark.asyncio
async def test_agentic_chat_failed_tool_read_does_not_ground_citation_and_fails_closed(
    db_session: Session,
) -> None:
    user, repo, _ = _seed_repo_with_files(
        db_session,
        files={"src/existing.py": "x = 1\ny = 2\n"},
    )
    initial_chunk = _make_retrieved_chunk(
        repo.id,
        uuid4(),
        "src/existing.py",
        1,
        2,
        "x = 1\ny = 2\n",
    )
    mock_retriever = AsyncMock()
    mock_retriever.retrieve.return_value = [initial_chunk]

    gateway = _ScriptedAgentGateway(
        tool_rounds=[
            [
                LLMToolCall(
                    id="c_bad",
                    name="read_file_range",
                    arguments={"file_path": "src/nonexistent.py", "start_line": 1, "end_line": 20},
                )
            ]
        ],
        final_payload={
            "answer": "Implemented in src/nonexistent.py lines 1-10.",
            "sources": [{"file": "src/nonexistent.py", "start_line": 1, "end_line": 10}],
            "confidence": "high",
        },
    )

    registry = create_default_registry()
    rag = RAGPipeline(
        retriever=mock_retriever,
        llm_gateway=gateway,  # type: ignore[arg-type]
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
    )
    orchestrator = AgentOrchestrator(
        llm_gateway=gateway,  # type: ignore[arg-type]
        tool_registry=registry,
        tool_executor=ToolExecutor(registry),
        rag_pipeline=rag,
    )

    ans = await orchestrator.run(
        question="Inspect src/nonexistent.py",
        repository_id=repo.id,
        user_id=None,
        db_session=db_session,
    )

    assert ans.status in ("no_match", "retrieval_degraded")
    assert ans.confidence == "low"
    assert ans.sources == []
    assert "Implemented in" not in ans.answer


@pytest.mark.asyncio
async def test_agentic_chat_github_fallback_tool_read_enforces_span_overlap(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh_content = "\n".join(f"gh_line_{i} = {i}" for i in range(1, 61))
    user, repo, _ = _seed_repo_with_files(
        db_session,
        files={"src/live.py": gh_content},
        with_chunks=False,
    )
    encoded = base64.b64encode(gh_content.encode("utf-8")).decode("ascii")

    async def _fake_get_file(self_client: Any, owner: str, repo_name: str, path: str, *, ref: str | None = None):
        if path == "src/live.py":
            return {
                "type": "file",
                "content": encoded,
                "encoding": "base64",
                "size": len(gh_content.encode("utf-8")),
                "sha": "e" * 40,
            }
        raise GitHubAPIError("Not Found", status_code=404)

    monkeypatch.setattr(
        "app.integrations.github.source_service.GitHubClient.get_installation_token",
        AsyncMock(return_value="ghs_test_token"),
    )
    monkeypatch.setattr(
        "app.integrations.github.source_service.GitHubClient.get_branch",
        AsyncMock(return_value={"commit": {"sha": "f" * 40}}),
    )
    monkeypatch.setattr(
        "app.integrations.github.source_service.GitHubClient.get_file_content",
        _fake_get_file,
    )

    mock_retriever = AsyncMock()
    mock_retriever.retrieve.return_value = []

    gateway = _ScriptedAgentGateway(
        tool_rounds=[
            [
                LLMToolCall(
                    id="c_gh",
                    name="read_file_range",
                    arguments={"file_path": "src/live.py", "start_line": 1, "end_line": 15},
                )
            ]
        ],
        final_payload={
            "answer": "Live file defines gh_line_5.",
            "sources": [
                {"file": "src/live.py", "start_line": 3, "end_line": 10},
                {"file": "src/live.py", "start_line": 40, "end_line": 50},
            ],
            "confidence": "high",
        },
    )

    registry = create_default_registry()
    rag = RAGPipeline(
        retriever=mock_retriever,
        llm_gateway=gateway,  # type: ignore[arg-type]
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
    )
    orchestrator = AgentOrchestrator(
        llm_gateway=gateway,  # type: ignore[arg-type]
        tool_registry=registry,
        tool_executor=ToolExecutor(registry),
        rag_pipeline=rag,
    )

    ans = await orchestrator.run(
        question="Read src/live.py lines 1-15",
        repository_id=repo.id,
        user_id=user.id,
        db_session=db_session,
    )

    assert ans.status == "completed"
    assert ans.confidence == "medium"
    assert [(s.file, s.start_line, s.end_line) for s in ans.sources] == [("src/live.py", 3, 10)]


@pytest.mark.asyncio
async def test_grounding_validation_p95_overhead_under_10ms(db_session: Session) -> None:
    """Measure span + DB grounding validation overhead for 30 chunks and 5 citations."""
    files = {f"src/mod_{i}.py": "\n".join(f"line_{j} = {j}" for j in range(1, 51)) for i in range(15)}
    _, repo, file_rows = _seed_repo_with_files(db_session, files=files)
    chunks = [
        _make_retrieved_chunk(
            repo.id,
            file_rows[f"src/mod_{i // 2}.py"].id,
            f"src/mod_{i // 2}.py",
            1 if i % 2 == 0 else 26,
            20 if i % 2 == 0 else 45,
            "code",
        )
        for i in range(30)
    ]
    answer = RepositoryAnswer(
        answer="Validated across 5 modules.",
        sources=[SourceReference(file=f"src/mod_{i}.py", start_line=2, end_line=15) for i in range(5)],
        confidence="high",
    )
    validator = GroundingValidator(db_session=db_session)

    # Warm-up
    await validator.validate_sources(answer, repo.id, retrieved_chunks=chunks)

    latencies_ms: list[float] = []
    for _ in range(40):
        t0 = time.perf_counter()
        res = await validator.validate_sources(answer, repo.id, retrieved_chunks=chunks)
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        assert res.status == "completed"
        assert len(res.sources) == 5

    latencies_ms.sort()
    p95_ms = latencies_ms[int(0.95 * len(latencies_ms)) - 1]
    assert p95_ms < 10.0, f"Grounding validation p95 {p95_ms:.3f}ms exceeded 10ms target"


@pytest.mark.asyncio
async def test_compressed_chunk_only_validates_retained_leading_lines(db_session: Session) -> None:
    """When budget trimming compresses a chunk to leading lines, omitted tail lines cannot pass grounding."""
    from unittest.mock import AsyncMock, MagicMock

    from ai.context.builder import ContextBuilder
    from ai.context.chat_context import compress_chunk
    from ai.llm.schemas import LLMResponse
    from ai.schemas.output import RepositoryAnswer

    source_lines = "\n".join(f"def fn_{i}():\n    return {i}" for i in range(1, 80))
    _, repo, file_rows = _seed_repo_with_files(db_session, files={"src/big.py": source_lines})
    big_chunk = _make_retrieved_chunk(repo.id, file_rows["src/big.py"].id, "src/big.py", 1, 158, source_lines)
    small_chunk = _make_retrieved_chunk(repo.id, file_rows["src/big.py"].id, "src/big.py", 1, 8, "def fn_1():\n    return 1")

    compressed = compress_chunk(big_chunk, budget=180)
    assert compressed is not None
    assert compressed.end_line < 158
    omitted_line = compressed.end_line + 10

    # Cite an omitted line -> must fail closed via GroundingValidator
    bad_llm = MagicMock()
    bad_llm.generate = AsyncMock(
        return_value=LLMResponse(
            content=json.dumps({
                "answer": "Claim referencing omitted tail line.",
                "sources": [{"file": "src/big.py", "start_line": omitted_line, "end_line": omitted_line + 1}],
                "confidence": "high",
            }),
            model="gemini-3.8-flash",
        )
    )
    retriever = MagicMock()
    retriever.retrieve = AsyncMock(return_value=[compressed])
    pipeline = RAGPipeline(
        retriever=retriever,
        llm_gateway=bad_llm,
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
        max_context_tokens=4000,
        max_output_tokens=200,
    )
    ans = await pipeline.chat("Explain fn", repo.id, [])
    assert ans.status == "no_match"
    assert ans.sources == []
    assert ans.confidence == "low"

    # Tight evidence budget where mandatory prompt (~1037 tokens) fits, but no useful code fits -> retrieval_degraded
    huge_single_line_chunk = _make_retrieved_chunk(
        repo.id, file_rows["src/big.py"].id, "src/big.py", 1, 2, "x = " + ("y + " * 150) + "z"
    )
    tiny_llm = MagicMock()
    tiny_llm.generate = AsyncMock()
    pipeline_exhausted = RAGPipeline(
        retriever=MagicMock(retrieve=AsyncMock(return_value=[huge_single_line_chunk])),
        llm_gateway=tiny_llm,
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
        context_builder=ContextBuilder(
            max_context_tokens=1150,
            provider="gemini",
            model="gemini-3.8-flash",
            reserved_output_tokens=50,
        ),
        max_output_tokens=50,
    )
    res_exh = await pipeline_exhausted.chat("Explain", repo.id, [])
    assert res_exh.status == "retrieval_degraded"
    assert res_exh.confidence == "low"
    tiny_llm.generate.assert_not_awaited()
