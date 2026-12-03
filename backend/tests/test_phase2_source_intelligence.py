"""Phase 2: Source Intelligence Reliability — Comprehensive & End-to-End Acceptance Tests.

Covers:
1. Area A — Source retrieval, path resolution, ambiguity detection, authorized GitHub fallback,
   and explicit error reporting across `read_file_range` and `get_symbol`.
2. Area B — JavaScript and TypeScript AST/structural chunking preserving top-level Express
   routes, middleware, initialization calls, exports, between-symbol code, and accurate
   `reconstruct_file_from_chunks` behavior.
3. Area C — Evidence-grounded Normal Chat & Agentic Chat preventing inventory-only hallucination,
   handling token-budget depletion cleanly, validating GitHub fallback & repo-prefixed
   citations in `GroundingValidator`, and propagating retrieval degradation.
4. Section 4 End-to-End Acceptance Test — Realistic Express application (server, DB connection,
   auth middleware, auth & notes routes, User & Note models) tested under:
   - Run 1: Full FileWalker -> IncrementalIndexer -> SQLite HybridRetriever -> AgentOrchestrator
   - Run 2: Simulated missing chunks recovered transparently via authorized GitHub fallback
   - Run 3: Both indexed chunks and GitHub fallback unavailable -> honest refusal with 0 guessing
"""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ai.agent.orchestrator import AgentOrchestrator
from ai.agent.schemas import AgentEvidenceItem, AgentToolContext
from ai.agent.tool_executor import ToolExecutor
from ai.agent.tool_registry import create_default_registry
from ai.agent.tools.get_symbol import run_get_symbol
from ai.agent.tools.read_file_range import run_read_file_range
from ai.context.builder import ContextBuilder
from ai.embeddings.client import EmbeddingProfile, l2_normalize_vector
from ai.llm.schemas import LLMResponse, LLMToolCall, LLMToolRequest, LLMToolResponse
from ai.pipeline import RAGPipeline
from ai.retrieval.base import CodeChunk as RetrievedCodeChunk, Retriever
from ai.retrieval.hybrid import HybridRetriever
from ai.schemas.grounding import GroundingValidator
from ai.schemas.output import RepositoryAnswer, SourceReference
from app.integrations.github.client import GitHubAPIError
from app.models.code_chunk import CodeChunk as DBCodeChunk
from app.models.code_symbol import CodeSymbol as DBCodeSymbol
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile as DBRepoFile
from app.models.user import User
from indexer.chunker import MAX_CHUNK_TOKENS, SymbolChunker, reconstruct_file_from_chunks
from indexer.incremental import IncrementalIndexer, compute_content_hash
from scanner.detector import LanguageDetector
from scanner.extractor import SymbolExtractor
from scanner.parser import Parser
from scanner.symbols import FileInfo, Symbol
from scanner.walker import FileWalker


EXPRESS_APP_FILES: dict[str, str] = {
    "src/server.js": "\n".join(
        [
            "const express = require('express');",
            "const { connectDatabase } = require('./db/connection');",
            "const { authenticateToken } = require('./middleware/auth');",
            "const authRoutes = require('./routes/auth');",
            "const notesRoutes = require('./routes/notes');",
            "",
            "const app = express();",
            "const PORT = process.env.PORT || 4000;",
            "",
            "app.use(express.json());",
            "app.use('/api/auth', authRoutes);",
            "app.use('/api/notes', authenticateToken, notesRoutes);",
            "",
            "app.get('/api/health', (req, res) => {",
            "  res.json({ status: 'ok', service: 'notes-api' });",
            "});",
            "",
            "async function startServer(port = PORT) {",
            "  await connectDatabase();",
            "  return app.listen(port, () => {",
            "    console.log(`Express server running on ${port}`);",
            "  });",
            "}",
            "",
            "if (require.main === module) {",
            "  startServer(PORT);",
            "}",
            "",
            "module.exports = { app, startServer };",
        ]
    ),
    "src/db/connection.js": "\n".join(
        [
            "const poolState = { connected: false, dsn: process.env.DATABASE_URL || 'postgres://localhost/notes' };",
            "",
            "async function connectDatabase() {",
            "  if (!poolState.connected) {",
            "    poolState.connected = true;",
            "  }",
            "  return poolState;",
            "}",
            "",
            "async function disconnectDatabase() {",
            "  poolState.connected = false;",
            "}",
            "",
            "module.exports = { connectDatabase, disconnectDatabase, poolState };",
        ]
    ),
    "src/middleware/auth.js": "\n".join(
        [
            "const { User } = require('../models/User');",
            "",
            "function authenticateToken(req, res, next) {",
            "  const header = req.headers.authorization || '';",
            "  const token = header.startsWith('Bearer ') ? header.slice(7) : '';",
            "  if (!token) {",
            "    return res.status(401).json({ error: 'Missing bearer token' });",
            "  }",
            "  const user = User.verifyToken(token);",
            "  if (!user) {",
            "    return res.status(403).json({ error: 'Invalid token' });",
            "  }",
            "  req.user = user;",
            "  return next();",
            "}",
            "",
            "module.exports = { authenticateToken };",
        ]
    ),
    "src/routes/auth.js": "\n".join(
        [
            "const express = require('express');",
            "const { User } = require('../models/User');",
            "",
            "const router = express.Router();",
            "",
            "router.post('/login', (req, res) => {",
            "  const { email, password } = req.body || {};",
            "  const user = User.authenticate(email, password);",
            "  if (!user) {",
            "    return res.status(401).json({ error: 'Invalid credentials' });",
            "  }",
            "  return res.json({ token: user.issueToken(), userId: user.id });",
            "});",
            "",
            "module.exports = router;",
        ]
    ),
    "src/routes/notes.js": "\n".join(
        [
            "const express = require('express');",
            "const { Note } = require('../models/Note');",
            "",
            "const router = express.Router();",
            "",
            "router.get('/', (req, res) => {",
            "  const notes = Note.listForUser(req.user.id);",
            "  return res.json({ notes });",
            "});",
            "",
            "router.post('/', (req, res) => {",
            "  const created = Note.createForUser(req.user.id, req.body.title, req.body.body);",
            "  return res.status(201).json({ note: created });",
            "});",
            "",
            "module.exports = router;",
        ]
    ),
    "src/models/User.js": "\n".join(
        [
            "class User {",
            "  constructor(id, email) {",
            "    this.id = id;",
            "    this.email = email;",
            "  }",
            "",
            "  issueToken() {",
            "    return `tok:${this.id}`;",
            "  }",
            "",
            "  static authenticate(email, password) {",
            "    if (!email || !password) return null;",
            "    return new User('user-1', email);",
            "  }",
            "",
            "  static verifyToken(token) {",
            "    if (!token.startsWith('tok:')) return null;",
            "    return { id: token.slice(4) };",
            "  }",
            "}",
            "",
            "module.exports = { User };",
        ]
    ),
    "src/models/Note.js": "\n".join(
        [
            "const NOTE_STORE = [];",
            "",
            "class Note {",
            "  constructor(id, ownerId, title, body) {",
            "    this.id = id;",
            "    this.ownerId = ownerId;",
            "    this.title = title;",
            "    this.body = body;",
            "  }",
            "",
            "  static listForUser(ownerId) {",
            "    return NOTE_STORE.filter((n) => n.ownerId === ownerId);",
            "  }",
            "",
            "  static createForUser(ownerId, title, body) {",
            "    const note = new Note(`note-${NOTE_STORE.length + 1}`, ownerId, title, body);",
            "    NOTE_STORE.push(note);",
            "    return note;",
            "  }",
            "}",
            "",
            "module.exports = { Note };",
        ]
    ),
}


SAMPLE_TYPESCRIPT_MODULE = "\n".join(
    [
        "import { EventEmitter } from 'events';",
        "import type { IncomingMessage } from 'http';",
        "",
        "export interface ServerConfig {",
        "  host: string;",
        "  port: number;",
        "}",
        "",
        "export class MetricsRegistry extends EventEmitter {",
        "  private counters = new Map<string, number>();",
        "",
        "  increment(name: string): number {",
        "    const next = (this.counters.get(name) ?? 0) + 1;",
        "    this.counters.set(name, next);",
        "    return next;",
        "  }",
        "}",
        "",
        "export const buildRequestContext = (",
        "  req: IncomingMessage,",
        "  config: ServerConfig,",
        "): string => {",
        "  return `${req.method || 'GET'}@${config.host}:${config.port}`;",
        "};",
        "",
        "const defaultRegistry = new MetricsRegistry();",
        "defaultRegistry.increment('boot');",
        "",
        "export { defaultRegistry };",
    ]
)


class _DeterministicV2EmbeddingService:
    dimensions = 768
    model_name = "jina-embeddings-v2-base-code"
    profile_version = "jina-code-v1"
    profile = EmbeddingProfile.jina_code_v1(dimensions=768)

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [l2_normalize_vector([0.6, 0.8] + [0.0] * 766, expected_dim=768) for _ in texts]

    async def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return await self.embed_documents(texts)


class _SQLiteChunkRetriever(Retriever):
    """Real SQLite-backed retriever querying persisted `CodeChunk` + `RepositoryFile` rows."""

    def __init__(self, db_session: Session, *, mode: str = "lexical") -> None:
        self._db = db_session
        self._mode = mode

    async def retrieve(
        self,
        query: str,
        repository_id: UUID | str,
        top_k: int = 8,
        **kwargs: Any,
    ) -> list[RetrievedCodeChunk]:
        repo_uuid = repository_id if isinstance(repository_id, UUID) else UUID(str(repository_id))
        rows = self._db.execute(
            select(DBCodeChunk, DBRepoFile.path)
            .join(DBRepoFile, DBCodeChunk.file_id == DBRepoFile.id)
            .where(DBCodeChunk.repository_id == repo_uuid)
        ).all()
        tokens = [t.lower() for t in re.findall(r"[a-zA-Z0-9_./-]+", query) if len(t) >= 2]
        scored: list[tuple[float, DBCodeChunk, str]] = []
        for chunk, file_path in rows:
            haystack = f"{file_path}\n{chunk.content}".lower()
            hits = sum(1 for tok in tokens if tok in haystack)
            if hits == 0 and tokens:
                continue
            score = float(hits) + (0.25 if self._mode == "vector" else 0.1)
            scored.append((score, chunk, file_path))
        scored.sort(key=lambda item: (-item[0], item[2], item[1].start_line))
        results: list[RetrievedCodeChunk] = []
        for score, chunk, file_path in scored[:top_k]:
            results.append(
                RetrievedCodeChunk(
                    id=chunk.id,
                    repository_id=chunk.repository_id,
                    file_id=chunk.file_id,
                    symbol_id=chunk.symbol_id,
                    content=chunk.content,
                    token_count=chunk.token_count,
                    start_line=chunk.start_line,
                    end_line=chunk.end_line,
                    content_hash=chunk.content_hash,
                    score=score,
                    file_path=file_path,
                    lexical_rank=score if self._mode == "lexical" else None,
                    vector_similarity=min(0.99, score / 10.0) if self._mode == "vector" else None,
                )
            )
        return results


class _EvidenceEchoGateway:
    """Agentic LLM double that executes scripted tool rounds and synthesizes grounded answers only from REPOSITORY DATA."""

    def __init__(self, tool_rounds: list[list[LLMToolCall]]) -> None:
        self._tool_rounds = list(tool_rounds)
        self.tool_requests: list[LLMToolRequest] = []
        self.generate_requests: list[Any] = []
        self.provider_name = "groq"

    async def generate_with_tools(self, request: LLMToolRequest) -> LLMToolResponse:
        self.tool_requests.append(request)
        idx = len(self.tool_requests) - 1
        if idx < len(self._tool_rounds):
            return LLMToolResponse(
                content="",
                tool_calls=self._tool_rounds[idx],
                model="openai/gpt-oss-120b",
                input_tokens=100,
                output_tokens=20,
                provider="groq",
            )
        return LLMToolResponse(
            content="Tool evidence collection complete.",
            tool_calls=[],
            model="openai/gpt-oss-120b",
            input_tokens=120,
            output_tokens=20,
            provider="groq",
        )

    async def generate(self, request: Any) -> LLMResponse:
        self.generate_requests.append(request)
        user_prompt = request.messages[-1].content
        sources: list[dict[str, Any]] = []
        # Parse rendered headers like: [1] src/server.js (lines 1-29) or --- src/server.js (lines 1–29) ---
        for match in re.finditer(
            r"(?:\[\d+\]\s+|---\s+)([^\s(]+)\s+\(lines?\s+(\d+)[–-](\d+)\)",
            user_prompt,
        ):
            fp, start_s, end_s = match.group(1), int(match.group(2)), int(match.group(3))
            if not any(s["file"] == fp and s["start_line"] == start_s for s in sources):
                sources.append(
                    {
                        "file": fp,
                        "start_line": start_s,
                        "end_line": end_s,
                        "symbol": None,
                    }
                )
        payload = {
            "answer": (
                "Grounded analysis from retrieved source files: "
                + (", ".join(f"{s['file']}:{s['start_line']}-{s['end_line']}" for s in sources) or "none")
            ),
            "sources": sources,
            "confidence": "high" if sources else "low",
        }
        return LLMResponse(
            content=json.dumps(payload),
            model=getattr(request, "model", "openai/gpt-oss-120b"),
            input_tokens=220,
            output_tokens=60,
            latency_ms=8.0,
            provider="groq",
        )


def _seed_repo(
    db_session: Session,
    *,
    name: str = "my-react-app",
    owner: str | None = None,
    language: str = "JavaScript",
) -> tuple[User, GitHubInstallation, Repository]:
    login = owner or f"dev-{uuid4().hex[:6]}"
    user = User(
        id=uuid4(),
        github_id=f"gh-{uuid4().hex[:8]}",
        login=login,
        email=f"{login}@example.com",
    )
    db_session.add(user)
    db_session.flush()

    installation = GitHubInstallation(
        id=uuid4(),
        user_id=user.id,
        installation_id="777888",
        account_login=login,
        permissions={"contents": "read"},
    )
    db_session.add(installation)
    db_session.flush()

    repo = Repository(
        id=uuid4(),
        user_id=user.id,
        installation_id=installation.id,
        github_repo_id=f"repo-{uuid4().hex[:8]}",
        owner=login,
        name=name,
        default_branch="main",
        language=language,
        sync_status=SyncStatus.SYNCED,
    )
    db_session.add(repo)
    db_session.commit()
    return user, installation, repo


def _persist_file_and_chunks(
    db_session: Session,
    repo: Repository,
    *,
    path: str,
    content: str,
    language: str = "JavaScript",
    with_chunks: bool = True,
) -> DBRepoFile:
    lines = content.splitlines()
    f_row = DBRepoFile(
        id=uuid4(),
        repository_id=repo.id,
        path=path,
        language=language,
        size_bytes=len(content.encode("utf-8")),
        line_count=len(lines),
        content_hash=compute_content_hash(content),
    )
    db_session.add(f_row)
    db_session.flush()

    if with_chunks:
        chunk_row = DBCodeChunk(
            id=uuid4(),
            repository_id=repo.id,
            file_id=f_row.id,
            content=content,
            token_count=max(1, len(content) // 4),
            embedding=[0.0] * 768,
            start_line=1,
            end_line=max(1, len(lines)),
            content_hash=compute_content_hash(content),
        )
        db_session.add(chunk_row)
        repo.file_count = (repo.file_count or 0) + 1
        repo.chunk_count = (repo.chunk_count or 0) + 1
    else:
        repo.file_count = (repo.file_count or 0) + 1

    db_session.commit()
    return f_row


def _mock_github_files(monkeypatch: pytest.MonkeyPatch, files_by_path: dict[str, str], *, fail_status: int | None = None) -> list[str]:
    requested_paths: list[str] = []

    async def _fake_get_file(
        self_client: Any, owner: str, repo_name: str, path: str, *, ref: str | None = None
    ) -> dict[str, Any]:
        requested_paths.append(path)
        if fail_status is not None:
            raise GitHubAPIError(f"HTTP {fail_status}", status_code=fail_status)
        if path in files_by_path:
            raw = files_by_path[path]
            encoded = base64.b64encode(raw.encode("utf-8")).decode("ascii")
            return {
                "type": "file",
                "content": encoded,
                "encoding": "base64",
                "size": len(raw.encode("utf-8")),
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
    return requested_paths


# =====================================================================
# 1. AREA A: Source Retrieval, Path Resolution & GitHub Fallback
# =====================================================================


@pytest.mark.asyncio
async def test_read_file_range_exact_and_prefix_normalization(db_session: Session) -> None:
    user, _, repo = _seed_repo(db_session, name="my-react-app")
    server_src = EXPRESS_APP_FILES["src/server.js"]
    _persist_file_and_chunks(db_session, repo, path="src/server.js", content=server_src)

    ctx = AgentToolContext(repository_id=repo.id, user_id=str(user.id), db_session=db_session)

    # Exact root-relative query
    res_exact = await run_read_file_range(
        "c1", {"file_path": "src/server.js", "start_line": 10, "end_line": 16}, ctx
    )
    assert res_exact.is_error is False
    assert res_exact.result["file_path"] == "src/server.js"
    assert res_exact.result["total_file_lines"] == len(server_src.splitlines())
    assert "app.use(express.json());" in res_exact.result["content"]
    assert "app.get('/api/health'" in res_exact.result["content"]

    # Repository-prefixed query against root-relative stored path
    res_prefixed = await run_read_file_range(
        "c2", {"file_path": "my-react-app/src/server.js", "start_line": 1, "end_line": 100}, ctx
    )
    assert res_prefixed.is_error is False
    assert res_prefixed.result["file_path"] == "src/server.js"
    assert res_prefixed.result["retrieval_source"] == "db_chunk"
    assert "module.exports = { app, startServer };" in res_prefixed.result["content"]


@pytest.mark.asyncio
async def test_read_file_range_reverse_prefix_and_ambiguous_suffix_rejection(db_session: Session) -> None:
    user, _, repo = _seed_repo(db_session, name="my-react-app")
    # Stored with repo prefix in DB, queried without prefix
    _persist_file_and_chunks(
        db_session, repo, path="my-react-app/src/config.js", content="module.exports = { port: 3000 };\n"
    )
    # Multiple ambiguous files under different sub-apps (plus ensure valid non-repo prefix `apps/` is NOT stripped)
    _persist_file_and_chunks(db_session, repo, path="apps/web/routes.js", content="// web routes\n")
    _persist_file_and_chunks(db_session, repo, path="apps/api/routes.js", content="// api routes\n")

    ctx = AgentToolContext(repository_id=repo.id, user_id=str(user.id), db_session=db_session)

    # Stored `my-react-app/src/config.js`, queried as `src/config.js`
    res_unprefixed = await run_read_file_range(
        "c_rev", {"file_path": "src/config.js", "start_line": 1, "end_line": 5}, ctx
    )
    assert res_unprefixed.is_error is False
    assert res_unprefixed.result["file_path"] == "my-react-app/src/config.js"
    assert "port: 3000" in res_unprefixed.result["content"]

    # Ambiguous suffix `routes.js` must fail explicitly with candidates
    res_ambig = await run_read_file_range(
        "c_ambig", {"file_path": "routes.js", "start_line": 1, "end_line": 10}, ctx
    )
    assert res_ambig.is_error is True
    assert res_ambig.result["status"] == "ambiguous_path"
    assert set(res_ambig.result["candidates"]) == {"apps/web/routes.js", "apps/api/routes.js"}

    # Missing path `apps/missing/routes.js` must NOT falsely strip `apps/` or fuzzy-match
    res_missing = await run_read_file_range(
        "c_miss", {"file_path": "apps/missing/routes.js", "start_line": 1, "end_line": 10}, ctx
    )
    assert res_missing.is_error is True
    assert res_missing.result["status"] != "ok"


@pytest.mark.asyncio
async def test_read_file_range_and_get_symbol_github_fallback_and_auth_checks(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, _, repo = _seed_repo(db_session, name="notes-service")
    other_user = User(
        id=uuid4(), github_id=f"gh-{uuid4().hex[:8]}", login="stranger", email="stranger@example.com"
    )
    db_session.add(other_user)
    db_session.commit()

    server_src = EXPRESS_APP_FILES["src/server.js"]
    # Metadata exists in DB with ZERO chunks
    _persist_file_and_chunks(db_session, repo, path="src/server.js", content=server_src, with_chunks=False)
    # Unindexed file exists only on GitHub
    gh_paths = _mock_github_files(
        monkeypatch,
        {
            "src/server.js": server_src,
            "src/middleware/auth.js": EXPRESS_APP_FILES["src/middleware/auth.js"],
        },
    )

    # 1) Authorized owner recovers missing chunks via GitHub fallback
    owner_ctx = AgentToolContext(repository_id=repo.id, user_id=str(user.id), db_session=db_session)
    res_range = await run_read_file_range(
        "c_gh_1", {"file_path": "notes-service/src/server.js", "start_line": 18, "end_line": 23}, owner_ctx
    )
    assert res_range.is_error is False
    assert res_range.result["retrieval_source"] == "github_fallback"
    assert res_range.result["total_file_lines"] == len(server_src.splitlines())
    assert "async function startServer" in res_range.result["content"]
    assert "src/server.js" in gh_paths

    # 2) `get_symbol` on completely unindexed file with repo prefix recovers symbol via GitHub prefix strip
    res_sym = await run_get_symbol(
        "c_sym_1", {"symbol_name": "authenticateToken", "file_path": "notes-service/src/middleware/auth.js"}, owner_ctx
    )
    assert res_sym.is_error is False
    assert res_sym.result["found"] is True
    assert res_sym.result["retrieval_source"] == "github_fallback"
    assert "notes-service/src/middleware/auth.js" in gh_paths and "src/middleware/auth.js" in gh_paths
    assert "req.headers.authorization" in res_sym.result["source_excerpt"]

    # 3) Out-of-bounds line range fails explicitly even after fallback
    res_oob = await run_read_file_range(
        "c_oob", {"file_path": "src/server.js", "start_line": 500, "end_line": 550}, owner_ctx
    )
    assert res_oob.is_error is True
    assert res_oob.result["status"] == "line_range_out_of_bounds"

    # 4) Unauthorized user (`other_user`) MUST NOT trigger GitHub fallback
    stranger_ctx = AgentToolContext(repository_id=repo.id, user_id=str(other_user.id), db_session=db_session)
    res_unauth = await run_read_file_range(
        "c_unauth", {"file_path": "src/server.js", "start_line": 1, "end_line": 10}, stranger_ctx
    )
    assert res_unauth.is_error is True
    assert res_unauth.result["status"] in ("github_auth_failed", "authorization_error", "github_access_denied", "chunks_missing")

    # 5) Missing file on GitHub (404) returns explicit `file_not_found` error
    res_404 = await run_read_file_range(
        "c_404", {"file_path": "src/does_not_exist.js", "start_line": 1, "end_line": 10}, owner_ctx
    )
    assert res_404.is_error is True
    assert res_404.result["status"] == "file_not_found"

    # 6) GitHub HTTP 403 denied on uncached file returns explicit error
    _mock_github_files(monkeypatch, {}, fail_status=403)
    res_403 = await run_read_file_range(
        "c_403", {"file_path": "src/routes/notes.js", "start_line": 1, "end_line": 10}, owner_ctx
    )
    assert res_403.is_error is True
    assert res_403.result["status"] in ("github_auth_failed", "github_access_denied", "authorization_error", "github_fetch_failed")


# =====================================================================
# 2. AREA B: JavaScript & TypeScript Chunking + File Reconstruction
# =====================================================================


@pytest.mark.parametrize("force_fallback", [False, True])
def test_js_express_chunking_preserves_top_level_and_reconstructs_cleanly(
    force_fallback: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    parser = Parser()
    if force_fallback:
        monkeypatch.setattr(parser, "parse", lambda *args, **kwargs: None)
    extractor = SymbolExtractor(parser=parser)
    chunker = SymbolChunker()

    content = EXPRESS_APP_FILES["src/server.js"]
    f_info = FileInfo(path="src/server.js", size_bytes=len(content.encode("utf-8")), language="JavaScript", is_binary=False)
    symbols = extractor.extract(f_info, content)
    repo_id, file_id = uuid4(), uuid4()
    chunks = chunker.chunk_symbols(
        repository_id=repo_id,
        file_id=file_id,
        symbols=symbols,
        content=content,
        language="JavaScript",
    )

    assert len(chunks) >= 2
    assert all(c.token_count <= MAX_CHUNK_TOKENS for c in chunks)
    joined = "\n".join(c.content for c in chunks)
    for snippet in (
        "app.use(express.json());",
        "app.use('/api/auth', authRoutes);",
        "app.use('/api/notes', authenticateToken, notesRoutes);",
        "app.get('/api/health'",
        "async function startServer",
        "startServer(PORT);",
        "module.exports = { app, startServer };",
    ):
        assert snippet in joined, f"Missing Express top-level snippet {snippet!r} (force_fallback={force_fallback})"

    reconstructed = reconstruct_file_from_chunks(chunks)
    for non_empty in [line for line in content.splitlines() if line.strip()]:
        assert non_empty in reconstructed

    # Out-of-range slice must return "" instead of falling back to wrong chunks
    assert reconstruct_file_from_chunks(chunks, start_line=900, end_line=950) == ""


@pytest.mark.parametrize("force_fallback", [False, True])
def test_typescript_chunking_preserves_interfaces_classes_arrow_and_exports(
    force_fallback: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    parser = Parser()
    if force_fallback:
        monkeypatch.setattr(parser, "parse", lambda *args, **kwargs: None)
    extractor = SymbolExtractor(parser=parser)
    chunker = SymbolChunker()

    f_info = FileInfo(
        path="src/metrics.ts",
        size_bytes=len(SAMPLE_TYPESCRIPT_MODULE.encode("utf-8")),
        language="TypeScript",
        is_binary=False,
    )
    symbols = extractor.extract(f_info, SAMPLE_TYPESCRIPT_MODULE)
    chunks = chunker.chunk_symbols(
        repository_id=uuid4(),
        file_id=uuid4(),
        symbols=symbols,
        content=SAMPLE_TYPESCRIPT_MODULE,
        language="TypeScript",
    )
    joined = "\n".join(c.content for c in chunks)
    for snippet in (
        "export interface ServerConfig",
        "export class MetricsRegistry extends EventEmitter",
        "export const buildRequestContext =",
        "const defaultRegistry = new MetricsRegistry();",
        "defaultRegistry.increment('boot');",
        "export { defaultRegistry };",
    ):
        assert snippet in joined


def test_reconstruct_file_from_chunks_out_of_range_and_line_preservation() -> None:
    repo_id, file_id = uuid4(), uuid4()
    src = EXPRESS_APP_FILES["src/routes/notes.js"]
    symbols = SymbolExtractor(parser=Parser()).extract(
        FileInfo(path="src/routes/notes.js", size_bytes=len(src), language="JavaScript", is_binary=False),
        src,
    )
    chunks = SymbolChunker().chunk_symbols(
        repository_id=repo_id, file_id=file_id, symbols=symbols, content=src, language="JavaScript"
    )
    partial = reconstruct_file_from_chunks(chunks, start_line=6, end_line=9)
    assert "router.get('/'," in partial
    assert "router.post('/'," not in partial
    assert reconstruct_file_from_chunks(chunks, start_line=100, end_line=120) == ""


# =====================================================================
# 3. AREA C: Grounding, Inventory Refusal & Budget Degradation
# =====================================================================


@pytest.mark.asyncio
async def test_inventory_only_normal_and_agentic_chat_refuse_without_llm_speculation(
    db_session: Session,
) -> None:
    user, _, repo = _seed_repo(db_session, name="inventory-only-repo")
    # Seed repository metadata ONLY (0 chunks, 0 GitHub fallback user/mock)
    _persist_file_and_chunks(
        db_session, repo, path="src/server.js", content=EXPRESS_APP_FILES["src/server.js"], with_chunks=False
    )

    mock_retriever = AsyncMock()
    mock_retriever.retrieve.return_value = []
    mock_llm = AsyncMock()
    mock_llm.provider_name = "groq"

    pipeline = RAGPipeline(
        retriever=mock_retriever,
        llm_gateway=mock_llm,
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
    )

    # Normal Chat must refuse without calling LLM.generate
    normal_answer = await pipeline.chat("List all Express routes in src/server.js", repo.id, [])
    assert normal_answer.status == "index_not_ready"
    assert normal_answer.confidence == "low"
    assert normal_answer.sources == []
    assert mock_llm.generate.await_count == 0

    # Agentic Chat without user_id/GitHub fallback must also refuse without calling LLM.generate
    gateway = _EvidenceEchoGateway(
        [[LLMToolCall(id="c_inv", name="read_file_range", arguments={"file_path": "src/server.js", "start_line": 1, "end_line": 30})]]
    )
    agent_pipeline = RAGPipeline(
        retriever=mock_retriever,
        llm_gateway=gateway,  # type: ignore[arg-type]
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
    )
    registry = create_default_registry()
    orchestrator = AgentOrchestrator(
        llm_gateway=gateway,  # type: ignore[arg-type]
        tool_registry=registry,
        tool_executor=ToolExecutor(registry),
        rag_pipeline=agent_pipeline,
    )
    agent_answer = await orchestrator.run(
        question="Explain src/server.js routes.",
        repository_id=repo.id,
        user_id=None,
        db_session=db_session,
    )
    assert agent_answer.status == "index_not_ready"
    assert agent_answer.confidence == "low"
    assert agent_answer.sources == []
    assert len(gateway.generate_requests) == 0


@pytest.mark.asyncio
async def test_normal_chat_token_budget_exhaustion_returns_retrieval_degraded(db_session: Session) -> None:
    _, _, repo = _seed_repo(db_session, name="tiny-budget-repo")
    big_content = "\n".join(f"const line_{i} = 'payload_{i}_" + ("x" * 20) + "';" for i in range(1, 200))
    f_row = _persist_file_and_chunks(db_session, repo, path="src/big.js", content=big_content, with_chunks=True)

    retrieved = [
        RetrievedCodeChunk(
            id=uuid4(),
            repository_id=repo.id,
            file_id=f_row.id,
            symbol_id=None,
            content=big_content,
            token_count=999999,  # Exceeds any chat context budget -> dropped by ContextBuilder
            start_line=1,
            end_line=199,
            content_hash=compute_content_hash(big_content),
            score=0.95,
            file_path="src/big.js",
        )
    ]
    mock_retriever = AsyncMock()
    mock_retriever.retrieve.return_value = retrieved
    mock_llm = AsyncMock()
    mock_llm.provider_name = "groq"

    pipeline = RAGPipeline(
        retriever=mock_retriever,
        llm_gateway=mock_llm,
        context_builder=ContextBuilder(max_context_tokens=10),
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
    )
    answer = await pipeline.chat("Summarize src/big.js", repo.id, [])
    assert answer.status == "retrieval_degraded"
    assert answer.confidence == "low"
    assert answer.sources == []
    assert mock_llm.generate.await_count == 0


@pytest.mark.asyncio
async def test_grounding_validator_accepts_github_fallback_and_repo_prefixed_citations(
    db_session: Session,
) -> None:
    _, _, repo = _seed_repo(db_session, name="my-react-app")
    # Note: file is NOT in repository_files DB table (unindexed GitHub fallback)
    gh_chunk = AgentEvidenceItem(
        repository_id=str(repo.id),
        source_type="file_read",
        file_path="src/middleware/auth.js",
        start_line=1,
        end_line=17,
        content=EXPRESS_APP_FILES["src/middleware/auth.js"],
        reason="read_file_range",
        retrieval_source="github_fallback",
        total_file_lines=17,
    ).to_code_chunk()

    raw_answer = RepositoryAnswer(
        answer="Auth checks Bearer header via authenticateToken.",
        sources=[
            SourceReference(
                file="my-react-app/src/middleware/auth.js",
                start_line=3,
                end_line=15,
                symbol="authenticateToken",
            )
        ],
        confidence="high",
    )
    validator = GroundingValidator(db_session=db_session)
    parsed = await validator.validate_sources(raw_answer, repo.id, retrieved_chunks=[gh_chunk])
    assert parsed.status == "completed"
    assert len(parsed.sources) == 1
    assert parsed.sources[0].file.endswith("src/middleware/auth.js")
    assert parsed.sources[0].start_line == 3
    assert parsed.sources[0].end_line == 15


# =====================================================================
# 4. SECTION 4 END-TO-END EXPRESS ACCEPTANCE TEST
# =====================================================================


@pytest.mark.asyncio
async def test_e2e_express_acceptance_full_indexed_missing_chunks_and_unavailable_refusal(
    db_session: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    End-to-End Acceptance Test with a realistic multi-file Express repository:
    - Run 1: Real FileWalker -> IncrementalIndexer -> persisted DB chunks -> SQLite HybridRetriever
             -> AgentOrchestrator -> grounded RepositoryAnswer citing Express init, DB, auth & routes.
    - Run 2: Delete `code_chunks` for `src/server.js` and `src/middleware/auth.js` -> authorized GitHub
             fallback seamlessly supplies source & verified citations survive GroundingValidator.
    - Run 3: Both DB chunks missing AND GitHub returning 403 -> honest refusal (`index_not_ready`)
             with zero hallucinated answers or invented endpoints.
    """
    user, _, repo = _seed_repo(db_session, name="express-notes-app", language="JavaScript")
    for rel_path, content in EXPRESS_APP_FILES.items():
        fp = tmp_path / rel_path
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")

    file_infos = FileWalker().walk(str(tmp_path))
    assert len(file_infos) == len(EXPRESS_APP_FILES)

    indexer = IncrementalIndexer(db_session=db_session, embedding_service=_DeterministicV2EmbeddingService())
    sync_stats = await indexer.sync(repo.id, file_infos, root_path=str(tmp_path))
    assert sync_stats["files_failed"] == 0
    assert sync_stats["chunks_persisted"] >= len(EXPRESS_APP_FILES)

    persisted_chunks = list(
        db_session.scalars(select(DBCodeChunk).where(DBCodeChunk.repository_id == repo.id)).all()
    )
    assert len(persisted_chunks) >= len(EXPRESS_APP_FILES)

    hybrid_retriever = HybridRetriever(
        vector_retriever=_SQLiteChunkRetriever(db_session, mode="vector"),
        lexical_retriever=_SQLiteChunkRetriever(db_session, mode="lexical"),
    )
    registry = create_default_registry()
    executor = ToolExecutor(registry)

    question = (
        "Explain how the Express server initializes, connects to the database, registers routes, "
        "and handles authentication. Cite the actual source files and line numbers."
    )
    tool_script = [
        [LLMToolCall(id="call_search", name="search_code", arguments={"query": "express server routes authenticateToken connectDatabase", "top_k": 8})],
        [
            LLMToolCall(id="call_r1", name="read_file_range", arguments={"file_path": "express-notes-app/src/server.js", "start_line": 1, "end_line": 40}),
            LLMToolCall(id="call_r3", name="read_file_range", arguments={"file_path": "src/middleware/auth.js", "start_line": 1, "end_line": 20}),
        ],
    ]

    # ---- RUN 1: Full DB-indexed pipeline ----
    gw1 = _EvidenceEchoGateway(tool_script)
    rag1 = RAGPipeline(
        retriever=hybrid_retriever,
        llm_gateway=gw1,  # type: ignore[arg-type]
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
    )
    orch1 = AgentOrchestrator(
        llm_gateway=gw1, tool_registry=registry, tool_executor=executor, rag_pipeline=rag1  # type: ignore[arg-type]
    )
    ans1 = await orch1.run(question=question, repository_id=repo.id, user_id=str(user.id), db_session=db_session)

    assert ans1.status == "completed"
    assert ans1.confidence == "high"
    cited_paths_1 = {s.file for s in ans1.sources}
    assert {"src/server.js", "src/db/connection.js", "src/middleware/auth.js", "src/routes/notes.js", "src/routes/auth.js"}.issubset(
        cited_paths_1
    )
    final_prompt_1 = gw1.generate_requests[-1].messages[-1].content
    for token in ("connectDatabase", "authenticateToken", "/api/notes", "/api/auth", "module.exports = { app, startServer };"):
        assert token in final_prompt_1

    # ---- RUN 2: Missing chunks for `src/server.js` & `src/middleware/auth.js` -> GitHub Fallback ----
    missing_file_ids = list(
        db_session.scalars(
            select(DBRepoFile.id).where(
                DBRepoFile.repository_id == repo.id,
                DBRepoFile.path.in_(["src/server.js", "src/middleware/auth.js"]),
            )
        ).all()
    )
    db_session.execute(delete(DBCodeChunk).where(DBCodeChunk.file_id.in_(missing_file_ids)))
    db_session.commit()

    _mock_github_files(monkeypatch, EXPRESS_APP_FILES)
    gw2 = _EvidenceEchoGateway(tool_script)
    rag2 = RAGPipeline(
        retriever=hybrid_retriever,
        llm_gateway=gw2,  # type: ignore[arg-type]
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
    )
    orch2 = AgentOrchestrator(
        llm_gateway=gw2, tool_registry=registry, tool_executor=executor, rag_pipeline=rag2  # type: ignore[arg-type]
    )
    ans2 = await orch2.run(question=question, repository_id=repo.id, user_id=str(user.id), db_session=db_session)

    assert ans2.status == "completed"
    cited_paths_2 = {s.file for s in ans2.sources}
    final_prompt_2 = gw2.generate_requests[-1].messages[-1].content
    assert "src/server.js" in cited_paths_2
    assert "src/middleware/auth.js" in cited_paths_2
    assert "app.use('/api/notes', authenticateToken, notesRoutes);" in final_prompt_2
    assert "const token = header.startsWith('Bearer ')" in final_prompt_2

    # ---- RUN 3: All DB chunks deleted AND GitHub 403 -> Honest refusal, ZERO LLM hallucination ----
    db_session.execute(delete(DBCodeChunk).where(DBCodeChunk.repository_id == repo.id))
    db_session.commit()
    _mock_github_files(monkeypatch, {}, fail_status=403)

    gw3 = _EvidenceEchoGateway(
        [
            [LLMToolCall(id="call_s3", name="search_code", arguments={"query": "express notes routes", "top_k": 5})],
            [LLMToolCall(id="call_r3_fail", name="read_file_range", arguments={"file_path": "src/routes/notes.js", "start_line": 1, "end_line": 20})],
        ]
    )
    rag3 = RAGPipeline(
        retriever=hybrid_retriever,
        llm_gateway=gw3,  # type: ignore[arg-type]
        grounding_validator=GroundingValidator(db_session=db_session),
        db_session=db_session,
    )
    orch3 = AgentOrchestrator(
        llm_gateway=gw3, tool_registry=registry, tool_executor=executor, rag_pipeline=rag3  # type: ignore[arg-type]
    )
    ans3 = await orch3.run(question=question, repository_id=repo.id, user_id=str(user.id), db_session=db_session)

    assert ans3.status in ("index_not_ready", "retrieval_degraded")
    assert ans3.confidence == "low"
    assert ans3.sources == []
    assert len(gw3.generate_requests) == 0
