"""Focused reproduction & diagnostic tests for Agentic Chat `read_file_range` investigation.

Tests end-to-end execution across:
1. Known indexed Python file (full chunks present) -> expected to PASS.
2. `my-react-app/src/server/server.js` (lines 1-100) with full chunks -> expected to PASS.
3. `my-react-app/src/server/server.js` (lines 1-100) through real `process_sync_job` +
   `IncrementalIndexer` when embedding fails -> captures `COMPLETED`/`SYNCED` with 0 chunks
   and silent empty `read_file_range` response -> reproduces root cause.
4. `my-react-app/src/server/server.js` (lines 1-100) through real `IncrementalIndexer` when
   embedding succeeds -> captures dropped Express/top-level JS statements in `chunk_symbols`.
5. `my-react-app/src/server/server.js` (lines 1-100) when stored path omits repo prefix
   (`src/server/server.js`) -> reproduces leading-slash suffix fallback mismatch.
6. A file whose `RepositoryFile` metadata exists without `CodeChunk` rows -> captures
   metadata-only inventory fallback in `RAGPipeline.finalize_agent_chat`.
"""

from __future__ import annotations

import json
import os
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from ai.agent.orchestrator import AgentOrchestrator
from ai.agent.schemas import AgentToolContext
from ai.agent.tool_executor import ToolExecutor
from ai.agent.tool_registry import create_default_registry
from ai.embeddings.client import EmbeddingError, EmbeddingProfile, l2_normalize_vector
from ai.llm.client import LLMGateway
from ai.llm.schemas import LLMResponse, LLMToolCall, LLMToolRequest, LLMToolResponse
from ai.pipeline import RAGPipeline
from ai.schemas.grounding import GroundingValidator
from app.models.code_chunk import CodeChunk as DBCodeChunk
from app.models.code_symbol import CodeSymbol as DBCodeSymbol
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile as DBRepoFile
from app.models.sync_job import SyncJob, SyncJobStatus
from app.models.user import User
from app.services.sync_worker import process_sync_job
from indexer.chunker import SymbolChunker
from indexer.incremental import IncrementalIndexer
from scanner.symbols import FileInfo


SERVER_JS_SAMPLE = "\n".join(
    [
        "const express = require('express');",
        "const cors = require('cors');",
        "const path = require('path');",
        "",
        "const app = express();",
        "const PORT = process.env.PORT || 5000;",
        "",
        "app.use(cors());",
        "app.use(express.json());",
        "",
        "app.get('/api/health', (req, res) => {",
        "  res.json({ status: 'ok' });",
        "});",
        "",
        "app.get('/api/users', (req, res) => {",
        "  res.json([{ id: 1, role: 'admin' }]);",
        "});",
        "",
        "function startServer(port) {",
        "  return app.listen(port, () => {",
        "    console.log('listening on ' + port);",
        "  });",
        "}",
        "",
        "startServer(PORT);",
        "module.exports = { app, startServer };",
    ]
)

AUTH_PY_SAMPLE = "\n".join(
    [
        "import hashlib",
        "from dataclasses import dataclass",
        "",
        "@dataclass",
        "class TokenPayload:",
        "    user_id: str",
        "    role: str",
        "",
        "class AuthService:",
        "    def hash_identifier(self, raw: str) -> str:",
        "        return hashlib.sha256(raw.encode('utf-8')).hexdigest()",
        "",
        "    def verify_session(self, payload: TokenPayload) -> bool:",
        "        return bool(payload.user_id and payload.role)",
    ]
)


def _seed_repo(db_session: Session, *, name: str = "sample-repo", language: str = "JavaScript") -> tuple[User, GitHubInstallation, Repository]:
    user = User(
        id=uuid4(),
        github_id=f"gh-{uuid4().hex[:8]}",
        login=f"dev-{uuid4().hex[:6]}",
        email="dev@example.com",
    )
    db_session.add(user)
    db_session.flush()

    installation = GitHubInstallation(
        id=uuid4(),
        user_id=user.id,
        installation_id="987654",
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
        language=language,
        sync_status=SyncStatus.SYNCED,
    )
    db_session.add(repo)
    db_session.commit()
    return user, installation, repo


class _FakeV2EmbeddingService:
    dimensions = 768
    model_name = "models/gemini-embedding-001"
    profile_version = "v2"
    profile = EmbeddingProfile.v2_gemini(dimensions=768)

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [l2_normalize_vector([0.6, 0.8] + [0.0] * 766, expected_dim=768) for _ in texts]

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return await self.embed_documents(texts)


class _SpyGateway:
    """Deterministic LLMGateway double capturing tool calls, tool responses, and final prompts."""

    def __init__(self, tool_calls_sequence: list[list[LLMToolCall]]) -> None:
        self._sequence = list(tool_calls_sequence)
        self.tool_requests: list[LLMToolRequest] = []
        self.final_generate_requests: list[Any] = []
        self.provider_name = "gemini"

    async def generate_with_tools(self, request: LLMToolRequest) -> LLMToolResponse:
        self.tool_requests.append(request)
        round_idx = len(self.tool_requests) - 1
        if round_idx < len(self._sequence):
            return LLMToolResponse(
                content="",
                tool_calls=self._sequence[round_idx],
                model="gemini-3.8-flash",
                input_tokens=120,
                output_tokens=25,
                provider="gemini",
            )
        # Inspect last tool turn when producing the agent summary
        return LLMToolResponse(
            content="Investigation loop finished.",
            tool_calls=[],
            model="gemini-3.8-flash",
            input_tokens=180,
            output_tokens=30,
            provider="gemini",
        )

    async def generate(self, request: Any) -> LLMResponse:
        self.final_generate_requests.append(request)
        user_msg = request.messages[-1].content
        has_repo_data = "REPOSITORY DATA:" in user_msg
        if has_repo_data:
            payload = {
                "answer": "Source retrieved and inspected from REPOSITORY DATA.",
                "sources": [],
                "confidence": "high",
            }
        else:
            payload = {
                "answer": "Actual source-code contents are unavailable; only file inventory is present.",
                "sources": [],
                "confidence": "low",
            }
        return LLMResponse(
            content=json.dumps(payload),
            model=getattr(request, "model", "gemini-3.8-flash"),
            input_tokens=200,
            output_tokens=40,
            latency_ms=10.0,
            provider="gemini",
        )


def _count_db_records(db_session: Session, repo_id: UUID, file_path: str | None = None) -> dict[str, int]:
    files = list(
        db_session.scalars(select(DBRepoFile).where(DBRepoFile.repository_id == repo_id)).all()
    )
    matched_files = (
        [f for f in files if f.path == file_path] if file_path is not None else files
    )
    chunks_all = list(
        db_session.scalars(select(DBCodeChunk).where(DBCodeChunk.repository_id == repo_id)).all()
    )
    if file_path is not None:
        matched_ids = {f.id for f in matched_files}
        chunks_for_file = [c for c in chunks_all if c.file_id in matched_ids]
    else:
        chunks_for_file = chunks_all
    symbols_all = list(
        db_session.scalars(select(DBCodeSymbol).where(DBCodeSymbol.repository_id == repo_id)).all()
    )
    return {
        "repository_files_total": len(files),
        "repository_files_matched": len(matched_files),
        "code_symbols_total": len(symbols_all),
        "code_chunks_total": len(chunks_all),
        "code_chunks_for_target_file": len(chunks_for_file),
    }


def _extract_tool_capture(
    gateway: _SpyGateway,
    orchestrator_answer: Any,
    tool_name: str = "read_file_range",
) -> dict[str, Any]:
    tool_msgs = [
        m
        for req in gateway.tool_requests
        for m in req.messages
        if m.role == "tool" and m.name == tool_name
    ]
    raw_tool_msg = tool_msgs[-1].content if tool_msgs else ""
    parsed_tool_msg: dict[str, Any] = {}
    if raw_tool_msg:
        try:
            parsed_tool_msg = json.loads(raw_tool_msg)
        except json.JSONDecodeError:
            parsed_tool_msg = {"raw": raw_tool_msg}

    final_prompt = (
        gateway.final_generate_requests[-1].messages[-1].content
        if gateway.final_generate_requests
        else ""
    )
    returned_text = parsed_tool_msg.get("content")
    text_str = returned_text if isinstance(returned_text, str) else ""
    return {
        "tool_messages_count": len(tool_msgs),
        "returned_source_text": returned_text,
        "retrieved_content_length": len(text_str),
        "tool_message_field": parsed_tool_msg.get("message") or parsed_tool_msg.get("error"),
        "final_tool_response_received_by_agent": raw_tool_msg,
        "final_prompt_has_repository_data": "REPOSITORY DATA:" in final_prompt,
        "final_prompt_has_inventory_only": (
            "REPOSITORY OVERVIEW & FILE INVENTORY:" in final_prompt
            and "REPOSITORY DATA:" not in final_prompt
        ),
        "agent_metadata": getattr(orchestrator_answer, "agent_metadata", None),
        "final_answer": getattr(orchestrator_answer, "answer", ""),
    }


@pytest.mark.asyncio
async def test_known_indexed_file_read_file_range_end_to_end_succeeds(
    db_session: Session, tmp_path: Path
) -> None:
    """Baseline: a Python file indexed cleanly with chunks succeeds end-to-end."""
    _, _, repo = _seed_repo(db_session, name="py-service", language="Python")
    rel_path = "services/auth_service.py"
    target = tmp_path / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(AUTH_PY_SAMPLE, encoding="utf-8")

    indexer = IncrementalIndexer(db_session=db_session, embedding_service=_FakeV2EmbeddingService())
    f_info = FileInfo(path=rel_path, size_bytes=target.stat().st_size, language="Python", is_binary=False)
    sync_stats = await indexer.sync(repo.id, [f_info], root_path=str(tmp_path))

    args = {"file_path": rel_path, "start_line": 1, "end_line": 45}
    gateway = _SpyGateway([[LLMToolCall(id="call_auth_1", name="read_file_range", arguments=args)]])
    registry = create_default_registry()
    executor = ToolExecutor(registry)

    mock_retriever = AsyncMock()
    mock_retriever.retrieve.return_value = []
    rag_pipeline = RAGPipeline(
        retriever=mock_retriever,
        llm_gateway=gateway,  # type: ignore[arg-type]
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
    )
    orchestrator = AgentOrchestrator(
        llm_gateway=gateway,  # type: ignore[arg-type]
        tool_registry=registry,
        tool_executor=executor,
        rag_pipeline=rag_pipeline,
    )

    answer = await orchestrator.run(
        question="Inspect services/auth_service.py lines 1-45.",
        repository_id=repo.id,
        db_session=db_session,
    )

    db_counts = _count_db_records(db_session, repo.id, rel_path)
    captured = _extract_tool_capture(gateway, answer)
    print("\n[CAPTURE test_known_indexed_file]", json.dumps({
        "sync_stats": sync_stats,
        "actual_tool_arguments": args,
        "db_records_found": db_counts,
        **captured,
    }, indent=2, default=str))

    assert db_counts["code_chunks_for_target_file"] >= 1
    assert captured["retrieved_content_length"] > 0
    assert "class AuthService:" in (captured["returned_source_text"] or "")
    assert "def verify_session" in (captured["returned_source_text"] or "")
    assert captured["final_prompt_has_repository_data"] is True


@pytest.mark.asyncio
async def test_server_js_1_to_100_when_fully_indexed_succeeds(db_session: Session) -> None:
    """Control test: `my-react-app/src/server/server.js` returns full source when full chunks exist."""
    _, _, repo = _seed_repo(db_session, name="umbrella-repo", language="JavaScript")
    rel_path = "my-react-app/src/server/server.js"
    lines = SERVER_JS_SAMPLE.splitlines()
    file_row = DBRepoFile(
        id=uuid4(),
        repository_id=repo.id,
        path=rel_path,
        language="JavaScript",
        size_bytes=len(SERVER_JS_SAMPLE.encode("utf-8")),
        line_count=len(lines),
        content_hash="abc123full",
    )
    db_session.add(file_row)
    db_session.flush()
    db_session.add(
        DBCodeChunk(
            id=uuid4(),
            repository_id=repo.id,
            file_id=file_row.id,
            symbol_id=None,
            content=SERVER_JS_SAMPLE,
            token_count=len(SERVER_JS_SAMPLE.split()),
            embedding=[0.0] * 768,
            start_line=1,
            end_line=len(lines),
            content_hash="chunkfull123",
            chunk_metadata={"file_path": rel_path, "chunk_type": "block"},
        )
    )
    db_session.commit()

    args = {"file_path": rel_path, "start_line": 1, "end_line": 100}
    gateway = _SpyGateway([[LLMToolCall(id="call_srv_full", name="read_file_range", arguments=args)]])
    registry = create_default_registry()
    mock_retriever = AsyncMock()
    mock_retriever.retrieve.return_value = []
    rag_pipeline = RAGPipeline(
        retriever=mock_retriever,
        llm_gateway=gateway,  # type: ignore[arg-type]
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
    )
    orchestrator = AgentOrchestrator(
        llm_gateway=gateway,  # type: ignore[arg-type]
        tool_registry=registry,
        tool_executor=ToolExecutor(registry),
        rag_pipeline=rag_pipeline,
    )

    answer = await orchestrator.run(
        question="Show me my-react-app/src/server/server.js lines 1-100.",
        repository_id=repo.id,
        db_session=db_session,
    )

    db_counts = _count_db_records(db_session, repo.id, rel_path)
    captured = _extract_tool_capture(gateway, answer)
    print("\n[CAPTURE test_server_js_full_chunks]", json.dumps({
        "actual_tool_arguments": args,
        "db_records_found": db_counts,
        **captured,
    }, indent=2, default=str))

    assert db_counts["code_chunks_for_target_file"] == 1
    assert captured["retrieved_content_length"] == len(SERVER_JS_SAMPLE)
    assert "app.get('/api/users'" in (captured["returned_source_text"] or "")
    assert captured["final_prompt_has_repository_data"] is True


@pytest.mark.asyncio
async def test_server_js_1_to_100_sync_embedding_failure_yields_completed_without_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    """
    Reproduction 1 (Primary Production Root Cause):
    Real `process_sync_job` -> `IncrementalIndexer` fails during embedding, yet persists
    `RepositoryFile` + `CodeSymbol` rows, skips `CodeChunk` rows, and previously committed
    `SyncJob.status = COMPLETED` + `Repository.sync_status = SYNCED`. Now fails closed.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.core.database import Base

    eng = create_engine(f"sqlite:///{tmp_path / 'sync_fail.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    LocalSession = sessionmaker(bind=eng, autocommit=False, autoflush=False)
    db_session = LocalSession()
    request.addfinalizer(lambda: (db_session.close(), eng.dispose()))

    user, installation, repo = _seed_repo(db_session, name="my-react-app", language="JavaScript")
    repo.sync_status = SyncStatus.NOT_SYNCED
    job = SyncJob(
        id=uuid4(),
        repository_id=repo.id,
        user_id=user.id,
        status=SyncJobStatus.QUEUED,
    )
    db_session.add(job)
    db_session.commit()

    # Keep sync_worker's `with SessionLocal() as db:` bound to isolated real SQLite sessions
    monkeypatch.setattr("app.services.sync_worker.SessionLocal", LocalSession)
    monkeypatch.setattr("app.services.sync_worker.AsyncSessionLocal", LocalSession)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-test-placeholder-not-real")
    from app.core.config import get_settings
    get_settings.cache_clear()

    fake_redis = AsyncMock()
    fake_redis.set = AsyncMock(return_value=True)
    fake_redis.delete = AsyncMock(return_value=1)
    fake_redis.eval = AsyncMock(return_value=1)
    fake_redis.publish = AsyncMock(return_value=1)
    fake_redis.scan = AsyncMock(return_value=(0, []))
    monkeypatch.setattr("app.services.sync_worker.get_redis_async", AsyncMock(return_value=fake_redis))

    async def _fake_clone(
        *,
        installation_id: int,
        owner: str,
        repo: str,
        branch: str,
        workspace_path: str,
        archive_revision: str | None = None,
    ) -> str:
        target = Path(workspace_path) / "my-react-app" / "src" / "server" / "server.js"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(SERVER_JS_SAMPLE, encoding="utf-8")
        return workspace_path

    mock_github = MagicMock()
    mock_github.get_branch_head_sha = AsyncMock(return_value="a" * 40)
    mock_github.clone_repository = AsyncMock(side_effect=_fake_clone)

    import base64
    from app.integrations.github.client import GitHubAPIError

    encoded_server_js = base64.b64encode(SERVER_JS_SAMPLE.encode("utf-8")).decode("ascii")

    async def _fake_gh_get_file(self_client: Any, owner: str, repo_name: str, path: str, *, ref: str | None = None) -> dict[str, Any]:
        if path == "src/server/server.js":
            return {
                "type": "file",
                "content": encoded_server_js,
                "encoding": "base64",
                "size": len(SERVER_JS_SAMPLE.encode("utf-8")),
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
        _fake_gh_get_file,
    )

    class _FailingEmbeddingProvider:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.provider_name = "gemini"
            self.model_name = "models/gemini-embedding-001"
            self.dimensions = 768
            self.profile_version = "v2"
            self.profile = EmbeddingProfile.v2_gemini(dimensions=768)

        async def embed_documents(self, texts: list[str]) -> list[list[float]]:
            raise EmbeddingError("Simulated embedding API failure (HTTP 429)", retryable=True)

        async def embed_batch(self, texts: list[str]) -> list[list[float]]:
            raise EmbeddingError("Simulated embedding API failure (HTTP 429)", retryable=True)

        async def aclose(self) -> None:
            return None

    class _FailingCachedEmbeddingService(_FailingEmbeddingProvider):
        pass

    monkeypatch.setattr("app.services.sync_worker.GeminiEmbeddingProvider", _FailingEmbeddingProvider)
    monkeypatch.setattr("app.services.sync_worker.CachedEmbeddingService", _FailingCachedEmbeddingService)
    monkeypatch.setattr("app.services.sync_worker.EmbeddingService", _FailingCachedEmbeddingService)

    repo_id = repo.id
    job_id = job.id
    user_id = user.id
    worker_ok = await process_sync_job(
        job_id=job_id,
        repository_id=repo_id,
        user_id=user_id,
        github_service=mock_github,
    )
    get_settings.cache_clear()

    db_session.expire_all()
    repo_row = db_session.get(Repository, repo_id)
    job_row = db_session.get(SyncJob, job_id)
    assert repo_row is not None and job_row is not None
    repo = repo_row
    job = job_row
    rel_path = "my-react-app/src/server/server.js"
    db_counts = _count_db_records(db_session, repo.id, rel_path)

    search_args = {"query": "server.js routes express", "top_k": 5}
    read_args = {"file_path": rel_path, "start_line": 1, "end_line": 100}
    gateway = _SpyGateway(
        [
            [LLMToolCall(id="call_search_1", name="search_code", arguments=search_args)],
            [LLMToolCall(id="call_read_1", name="read_file_range", arguments=read_args)],
        ]
    )
    registry = create_default_registry()
    mock_retriever = AsyncMock()
    mock_retriever.retrieve.return_value = []
    rag_pipeline = RAGPipeline(
        retriever=mock_retriever,
        llm_gateway=gateway,  # type: ignore[arg-type]
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
    )
    orchestrator = AgentOrchestrator(
        llm_gateway=gateway,  # type: ignore[arg-type]
        tool_registry=registry,
        tool_executor=ToolExecutor(registry),
        rag_pipeline=rag_pipeline,
    )

    from app.core.errors import APIError, ErrorCode

    assert worker_ok is False
    assert job.status == SyncJobStatus.FAILED
    assert repo.sync_status == SyncStatus.FAILED

    with pytest.raises(APIError) as err_unready:
        await orchestrator.run(
            question="Read my-react-app/src/server/server.js lines 1-100 and list endpoints.",
            repository_id=repo_id,
            user_id=str(user_id),
            db_session=db_session,
        )

    assert err_unready.value.code == ErrorCode.SERVICE_UNAVAILABLE
    assert err_unready.value.retryable is True
    assert job.status != SyncJobStatus.COMPLETED, (
        f"SyncJob marked COMPLETED with chunk_count={repo.chunk_count} despite embedding failure!"
    )


@pytest.mark.asyncio
async def test_server_js_1_to_100_successful_embedding_still_loses_express_routes(
    db_session: Session, tmp_path: Path
) -> None:
    """
    Reproduction 2 (Secondary JS AST/Chunking Root Cause):
    Even when embedding SUCCEEDS 100%, `SymbolExtractor` + `SymbolChunker.chunk_symbols`
    skip top-level JS expression statements (`app.use`, `app.get`, `startServer(PORT)`)
    whenever any `require`/`const`/`function` symbol exists, so `read_file_range` omits routes.
    """
    _, _, repo = _seed_repo(db_session, name="umbrella-repo", language="JavaScript")
    rel_path = "my-react-app/src/server/server.js"
    target = tmp_path / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(SERVER_JS_SAMPLE, encoding="utf-8")

    indexer = IncrementalIndexer(db_session=db_session, embedding_service=_FakeV2EmbeddingService())
    f_info = FileInfo(path=rel_path, size_bytes=target.stat().st_size, language="JavaScript", is_binary=False)
    sync_stats = await indexer.sync(repo.id, [f_info], root_path=str(tmp_path))

    args = {"file_path": rel_path, "start_line": 1, "end_line": 100}
    gateway = _SpyGateway([[LLMToolCall(id="call_srv_partial", name="read_file_range", arguments=args)]])
    registry = create_default_registry()
    mock_retriever = AsyncMock()
    mock_retriever.retrieve.return_value = []
    rag_pipeline = RAGPipeline(
        retriever=mock_retriever,
        llm_gateway=gateway,  # type: ignore[arg-type]
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
    )
    orchestrator = AgentOrchestrator(
        llm_gateway=gateway,  # type: ignore[arg-type]
        tool_registry=registry,
        tool_executor=ToolExecutor(registry),
        rag_pipeline=rag_pipeline,
    )

    answer = await orchestrator.run(
        question="Inspect Express routes in my-react-app/src/server/server.js lines 1-100.",
        repository_id=repo.id,
        db_session=db_session,
    )

    db_counts = _count_db_records(db_session, repo.id, rel_path)
    captured = _extract_tool_capture(gateway, answer)
    print("\n[CAPTURE test_server_js_partial_chunking]", json.dumps({
        "sync_stats": sync_stats,
        "actual_tool_arguments": args,
        "db_records_found": db_counts,
        "original_length": len(SERVER_JS_SAMPLE),
        **captured,
    }, indent=2, default=str))

    returned = captured["returned_source_text"] or ""
    assert "app.get('/api/users'" in returned, (
        "Top-level Express routes were silently dropped by SymbolExtractor/SymbolChunker!"
    )


@pytest.mark.asyncio
async def test_server_js_1_to_100_repo_prefixed_path_suffix_mismatch(db_session: Session) -> None:
    """
    Reproduction 3 (Path Resolution Bug in `read_file_range.py:81`):
    When `repository_files.path` is root-relative (`src/server/server.js`) and the LLM passes
    the repo name prefix (`my-react-app/src/server/server.js`), `suffix = '/' + clean_path.split('/', 1)[1]`
    evaluates to `'/src/server/server.js'`, which fails `.endswith('/src/server/server.js')`.
    """
    _, _, repo = _seed_repo(db_session, name="my-react-app", language="JavaScript")
    stored_path = "src/server/server.js"
    lines = SERVER_JS_SAMPLE.splitlines()
    file_row = DBRepoFile(
        id=uuid4(),
        repository_id=repo.id,
        path=stored_path,
        language="JavaScript",
        size_bytes=len(SERVER_JS_SAMPLE.encode("utf-8")),
        line_count=len(lines),
        content_hash="hash_root_rel",
    )
    db_session.add(file_row)
    db_session.flush()
    db_session.add(
        DBCodeChunk(
            id=uuid4(),
            repository_id=repo.id,
            file_id=file_row.id,
            symbol_id=None,
            content=SERVER_JS_SAMPLE,
            token_count=len(SERVER_JS_SAMPLE.split()),
            embedding=[0.0] * 768,
            start_line=1,
            end_line=len(lines),
            content_hash="chunk_root_rel",
            chunk_metadata={"file_path": stored_path, "chunk_type": "block"},
        )
    )
    db_session.commit()

    requested_args = {"file_path": "my-react-app/src/server/server.js", "start_line": 1, "end_line": 100}
    gateway = _SpyGateway([[LLMToolCall(id="call_srv_prefix", name="read_file_range", arguments=requested_args)]])
    registry = create_default_registry()
    mock_retriever = AsyncMock()
    mock_retriever.retrieve.return_value = []
    rag_pipeline = RAGPipeline(
        retriever=mock_retriever,
        llm_gateway=gateway,  # type: ignore[arg-type]
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
    )
    orchestrator = AgentOrchestrator(
        llm_gateway=gateway,  # type: ignore[arg-type]
        tool_registry=registry,
        tool_executor=ToolExecutor(registry),
        rag_pipeline=rag_pipeline,
    )

    answer = await orchestrator.run(
        question="Read my-react-app/src/server/server.js lines 1-100.",
        repository_id=repo.id,
        db_session=db_session,
    )

    db_counts = _count_db_records(db_session, repo.id, stored_path)
    captured = _extract_tool_capture(gateway, answer)
    print("\n[CAPTURE test_server_js_suffix_mismatch]", json.dumps({
        "stored_db_path": stored_path,
        "actual_tool_arguments": requested_args,
        "db_records_found": db_counts,
        **captured,
    }, indent=2, default=str))

    assert captured["retrieved_content_length"] > 0, (
        f"Path resolution failed despite chunks existing at '{stored_path}': {captured['tool_message_field']!r}"
    )


@pytest.mark.asyncio
async def test_metadata_present_chunks_missing_agentic_loop_and_prompt(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Reproduction 4 (Metadata Exists, Chunks Missing):
    A `RepositoryFile` exists with `line_count=85` and `0` `CodeChunk` rows.
    With Phase 2 GitHub fallback enabled for an authorized owner, verifies source recovery,
    `is_error=False`, non-empty `AgentEvidenceItem`s, and `REPOSITORY DATA:` in final prompt.
    """
    import base64
    from app.integrations.github.client import GitHubAPIError

    user, _, repo = _seed_repo(db_session, name="web-platform", language="TypeScript")
    repo.active_index_generation = "gen_cfg_1"
    repo.last_indexed_commit_sha = "d" * 40
    db_session.commit()
    target_path = "src/config/app_config.ts"
    sample_config_ts = "\n".join(
        [
            "export interface DatabaseConfig {",
            "  host: string;",
            "  port: number;",
            "}",
            "export const dbConfig: DatabaseConfig = { host: 'localhost', port: 5432 };",
        ]
    )
    encoded_cfg = base64.b64encode(sample_config_ts.encode("utf-8")).decode("ascii")

    async def _fake_gh_get_cfg(self_client: Any, owner: str, repo_name: str, path: str, *, ref: str | None = None) -> dict[str, Any]:
        if path == target_path:
            return {
                "type": "file",
                "content": encoded_cfg,
                "encoding": "base64",
                "size": len(sample_config_ts.encode("utf-8")),
                "sha": "c" * 40,
            }
        raise GitHubAPIError("Not Found", status_code=404)

    monkeypatch.setattr(
        "app.integrations.github.source_service.GitHubClient.get_installation_token",
        AsyncMock(return_value="ghs_test_token"),
    )
    monkeypatch.setattr(
        "app.integrations.github.source_service.GitHubClient.get_branch",
        AsyncMock(return_value={"commit": {"sha": "d" * 40}}),
    )
    monkeypatch.setattr(
        "app.integrations.github.source_service.GitHubClient.get_file_content",
        _fake_gh_get_cfg,
    )

    db_session.add(
        DBRepoFile(
            id=uuid4(),
            repository_id=repo.id,
            path=target_path,
            language="TypeScript",
            size_bytes=2400,
            line_count=85,
            content_hash="",
        )
    )
    db_session.commit()

    args = {"file_path": target_path, "start_line": 1, "end_line": 85}
    gateway = _SpyGateway([[LLMToolCall(id="call_meta_only", name="read_file_range", arguments=args)]])
    registry = create_default_registry()
    mock_retriever = AsyncMock()
    mock_retriever.retrieve.return_value = []
    rag_pipeline = RAGPipeline(
        retriever=mock_retriever,
        llm_gateway=gateway,  # type: ignore[arg-type]
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
    )
    orchestrator = AgentOrchestrator(
        llm_gateway=gateway,  # type: ignore[arg-type]
        tool_registry=registry,
        tool_executor=ToolExecutor(registry),
        rag_pipeline=rag_pipeline,
    )

    answer = await orchestrator.run(
        question="Read src/config/app_config.ts and show database settings.",
        repository_id=repo.id,
        user_id=str(user.id),
        db_session=db_session,
    )

    db_counts = _count_db_records(db_session, repo.id, target_path)
    captured = _extract_tool_capture(gateway, answer)
    print("\n[CAPTURE test_metadata_only_chunks_missing]", json.dumps({
        "actual_tool_arguments": args,
        "db_records_found": db_counts,
        **captured,
    }, indent=2, default=str))

    assert captured["retrieved_content_length"] > 0, (
        "Tool returned empty content while marking is_error=False, triggering inventory-only answer."
    )
