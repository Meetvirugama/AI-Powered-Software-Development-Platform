"""Mutation-targeted tests for previously low-kill / zero-kill backend infrastructure and repositories.

Covers:
- app.core.http_cache (ETag generation, weak-prefix matching, 304 responses, repo index tokens)
- app.repositories.symbol_edge_repository (multi-tenant isolation on source and target edges)
- app.repositories.chat_repository (titles, tenant ownership, pagination, deletion cascade, replay)
- app.services.repository_metadata_service (npm, pip, pyproject, go.mod, Cargo, Pipfile parsers)
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

from fastapi import Response
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.core.http_cache import (
    _strip_weak_prefix,
    apply_cache_headers,
    compute_etag,
    etag_matches,
    not_modified,
    repository_index_token,
)
from app.models.chat_conversation import CHAT_TITLE_MAX_CHARS
from app.models.code_chunk import CodeChunk
from app.models.code_symbol import CodeSymbol
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.models.symbol_edge import EdgeRelationType, SymbolEdge
from app.models.user import User
from app.repositories.chat_repository import HISTORY_REPLAY_LIMIT, ChatRepository, title_from_question
from app.repositories.symbol_edge_repository import SymbolEdgeRepository
from app.services.repository_metadata_service import extract_repository_dependencies


def _make_request(headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    return Request({"type": "http", "method": "GET", "path": "/", "headers": raw_headers})


def _seed_user_and_two_repos(db: Session, suffix: str = "a"):
    u1 = User(id=uuid.uuid4(), github_id=f"gh_u1_{suffix}_{uuid.uuid4().hex[:6]}", login=f"u1_{suffix}_{uuid.uuid4().hex[:6]}")
    u2 = User(id=uuid.uuid4(), github_id=f"gh_u2_{suffix}_{uuid.uuid4().hex[:6]}", login=f"u2_{suffix}_{uuid.uuid4().hex[:6]}")
    db.add_all([u1, u2])
    db.flush()

    inst1 = GitHubInstallation(id=uuid.uuid4(), user_id=u1.id, installation_id=f"inst1_{uuid.uuid4().hex[:8]}", account_login=u1.login)
    inst2 = GitHubInstallation(id=uuid.uuid4(), user_id=u2.id, installation_id=f"inst2_{uuid.uuid4().hex[:8]}", account_login=u2.login)
    db.add_all([inst1, inst2])
    db.flush()

    r1 = Repository(
        id=uuid.uuid4(), user_id=u1.id, installation_id=inst1.id,
        github_repo_id=f"r1_{uuid.uuid4().hex[:6]}", owner=u1.login, name="repo-one",
    )
    r2 = Repository(
        id=uuid.uuid4(), user_id=u2.id, installation_id=inst2.id,
        github_repo_id=f"r2_{uuid.uuid4().hex[:6]}", owner=u2.login, name="repo-two",
    )
    db.add_all([r1, r2])
    db.commit()
    return u1, u2, r1, r2


# ---------------------------------------------------------------------------
# app.core.http_cache
# ---------------------------------------------------------------------------


def test_http_cache_etag_compute_strip_and_matching():
    tag_none = compute_etag("repo", None, 42)
    tag_empty = compute_etag("repo", "", 42)
    tag_other = compute_etag("repo", "sha", 43)

    assert tag_none.startswith('W/"') and tag_none.endswith('"')
    assert len(tag_none) == 36  # W/" + 32 hex + "
    assert tag_none == tag_empty
    assert tag_none != tag_other

    assert _strip_weak_prefix('  w/"abc"  ') == '"abc"'
    assert _strip_weak_prefix('W/ "abc"') == '"abc"'
    assert _strip_weak_prefix('"strong"') == '"strong"'

    # Missing header -> False
    assert etag_matches(_make_request(), tag_none) is False
    # Exact weak & lowercase weak & strong match
    assert etag_matches(_make_request({"If-None-Match": tag_none}), tag_none) is True
    assert etag_matches(_make_request({"If-None-Match": tag_none.replace("W/", "w/")}), tag_none) is True
    assert etag_matches(_make_request({"If-None-Match": tag_none[2:]}), tag_none) is True
    # Multiple candidates with blank entries
    assert etag_matches(_make_request({"If-None-Match": f'  , "nope" , {tag_none}'}), tag_none) is True
    # Wildcard
    assert etag_matches(_make_request({"If-None-Match": "*"}), tag_none) is True
    # Non-matching non-empty candidates -> False
    assert etag_matches(_make_request({"If-None-Match": '"different", "other"'}), tag_none) is False


def test_http_cache_headers_not_modified_and_repository_token():
    resp = Response(content=b"ok", status_code=200)
    etag = 'W/"deadbeef"'
    apply_cache_headers(resp, etag)
    assert resp.headers["ETag"] == etag
    assert resp.headers["Cache-Control"] == "private, no-cache"
    assert resp.headers["Vary"] == "Cookie, Authorization"

    nm = not_modified(etag)
    assert nm.status_code == 304
    assert nm.headers["ETag"] == etag
    assert nm.headers["Cache-Control"] == "private, no-cache"
    assert nm.headers["Vary"] == "Cookie, Authorization"

    # Both commit SHA and last_synced_at None -> None
    empty_repo = SimpleNamespace(last_indexed_commit_sha=None, last_synced_at=None)
    assert repository_index_token(empty_repo) is None

    # Only last_synced_at set (must NOT return None)
    synced_only = SimpleNamespace(
        last_indexed_commit_sha=None,
        last_synced_at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
        active_index_generation="gen_2",
        default_branch="develop",
        sync_status=SyncStatus.SYNCED,
    )
    tok = repository_index_token(synced_only)
    assert tok == "develop||gen_2|2026-01-02T03:04:05+00:00|SYNCED"

    # Only commit SHA set (must NOT return None)
    sha_only = SimpleNamespace(
        last_indexed_commit_sha="abc123",
        last_synced_at=None,
        active_index_generation=None,
        default_branch="main",
        sync_status="SYNCED",
    )
    assert repository_index_token(sha_only) == "main|abc123|||SYNCED"


# ---------------------------------------------------------------------------
# app.repositories.symbol_edge_repository
# ---------------------------------------------------------------------------


def test_symbol_edge_repository_queries_and_isolation(db_session: Session):
    _, _, r1, r2 = _seed_user_and_two_repos(db_session, "sym")

    f1 = RepositoryFile(repository_id=r1.id, path="a.py", language="python", size_bytes=10, line_count=2, content_hash="h1")
    f2 = RepositoryFile(repository_id=r2.id, path="b.py", language="python", size_bytes=10, line_count=2, content_hash="h2")
    db_session.add_all([f1, f2])
    db_session.flush()

    s1_src = CodeSymbol(file_id=f1.id, repository_id=r1.id, name="src_1", kind="function", start_line=1, end_line=5)
    s1_dst = CodeSymbol(file_id=f1.id, repository_id=r1.id, name="dst_1", kind="function", start_line=6, end_line=10)
    s1_other = CodeSymbol(file_id=f1.id, repository_id=r1.id, name="other_1", kind="function", start_line=11, end_line=15)
    s2_src = CodeSymbol(file_id=f2.id, repository_id=r2.id, name="src_2", kind="function", start_line=1, end_line=5)
    s2_dst = CodeSymbol(file_id=f2.id, repository_id=r2.id, name="dst_2", kind="function", start_line=6, end_line=10)
    db_session.add_all([s1_src, s1_dst, s1_other, s2_src, s2_dst])
    db_session.flush()

    e1 = SymbolEdge(repository_id=r1.id, source_symbol_id=s1_src.id, target_symbol_id=s1_dst.id, edge_type=EdgeRelationType.CALLS.value)
    e2 = SymbolEdge(repository_id=r1.id, source_symbol_id=s1_other.id, target_symbol_id=s1_other.id, edge_type=EdgeRelationType.CALLS.value)
    e3 = SymbolEdge(repository_id=r2.id, source_symbol_id=s2_src.id, target_symbol_id=s2_dst.id, edge_type=EdgeRelationType.CALLS.value)
    db_session.add_all([e1, e2, e3])
    db_session.commit()

    edge_repo = SymbolEdgeRepository(db_session)
    out = edge_repo.get_edges_for_source_symbol(r1.id, s1_src.id)
    assert [e.id for e in out] == [e1.id]
    assert edge_repo.get_edges_for_source_symbol(r2.id, s1_src.id) == []

    inc = edge_repo.get_edges_for_target_symbol(r1.id, s1_dst.id)
    assert [e.id for e in inc] == [e1.id]
    assert edge_repo.get_edges_for_target_symbol(r2.id, s1_dst.id) == []


# ---------------------------------------------------------------------------
# app.repositories.chat_repository
# ---------------------------------------------------------------------------


def test_title_from_question_boundaries():
    assert title_from_question("") == "New conversation"
    assert title_from_question("   \n\t  ") == "New conversation"
    assert title_from_question("  hello   world \n ") == "hello world"

    exact = "x" * CHAT_TITLE_MAX_CHARS
    assert title_from_question(exact) == exact

    too_long = ("word " * 40).strip()
    assert len(too_long) > CHAT_TITLE_MAX_CHARS
    truncated = title_from_question(too_long)
    assert truncated.endswith("…")
    assert len(truncated) <= CHAT_TITLE_MAX_CHARS
    assert not truncated[:-1].endswith(" ")


def test_chat_repository_crud_isolation_pagination_and_replay(db_session: Session):
    u1, u2, r1, r2 = _seed_user_and_two_repos(db_session, "chat")
    chat_repo = ChatRepository(db_session)

    c1 = chat_repo.create_conversation(u1.id, r1.id, title=None)
    assert c1.title == "New conversation"
    assert c1.message_count == 0

    c2 = chat_repo.create_conversation(u1.id, r1.id, title="Second   Chat")
    assert c2.title == "Second Chat"

    other_repo_conv = chat_repo.create_conversation(u1.id, r2.id, title="Other Repo")
    other_user_conv = chat_repo.create_conversation(u2.id, r1.id, title="Other User")

    # Tenant & repository ownership filters (kills == -> != mutants)
    assert chat_repo.get_owned_conversation(c1.id, u1.id, r1.id).id == c1.id
    assert chat_repo.get_owned_conversation(c1.id, u2.id, r1.id) is None
    assert chat_repo.get_owned_conversation(c1.id, u1.id, r2.id) is None
    assert chat_repo.get_owned_conversation(other_repo_conv.id, u1.id, r1.id) is None
    assert chat_repo.get_owned_conversation(other_user_conv.id, u1.id, r1.id) is None

    # List & pagination
    items, total = chat_repo.list_conversations(u1.id, r1.id, offset=0, limit=1)
    assert total == 2
    assert len(items) == 1
    items_page2, total_p2 = chat_repo.list_conversations(u1.id, r1.id, offset=1, limit=5)
    assert total_p2 == 2
    assert len(items_page2) == 1
    assert items[0].id != items_page2[0].id

    # Rename & append_exchange
    renamed = chat_repo.rename_conversation(c2, "Renamed   Thread")
    assert renamed.title == "Renamed Thread"

    u_msg1, a_msg1 = chat_repo.append_exchange(
        c1,
        "How does login work?",
        {"answer": "Via JWT tokens", "sources": [{"file": "auth.py"}], "confidence": "high", "status": "completed"},
        mode="normal",
    )
    assert c1.message_count == 2
    assert c1.title == "How does login work?"
    assert a_msg1.created_at > u_msg1.created_at

    # Subsequent append preserves existing title & increments count by 2
    _, a_msg2 = chat_repo.append_exchange(
        c1, "Follow up question?", {"answer": "See lines 10-20", "sources": None}, mode="agentic"
    )
    assert c1.message_count == 4
    assert c1.title == "How does login work?"
    assert a_msg1.sources == [{"file": "auth.py"}]
    assert a_msg2.sources == []

    # Custom title on message_count==0 is preserved (kills L138 and->or / not x->x)
    c_custom = chat_repo.create_conversation(u1.id, r1.id, title="Keep Custom Title")
    chat_repo.append_exchange(c_custom, "First question", {"answer": "Reply"}, mode="normal")
    assert c_custom.title == "Keep Custom Title"

    # Empty title on message_count==0 is replaced by question title
    c_empty = chat_repo.create_conversation(u1.id, r1.id, title="Temp")
    c_empty.title = ""
    db_session.commit()
    chat_repo.append_exchange(c_empty, "Derived title?", {"answer": "Yes"}, mode="normal")
    assert c_empty.title == "Derived title?"

    # Full history vs bounded limit preserves chronological order
    all_msgs = chat_repo.list_messages(c1.id)
    assert [m.content for m in all_msgs] == [
        "How does login work?",
        "Via JWT tokens",
        "Follow up question?",
        "See lines 10-20",
    ]
    recent_two = chat_repo.list_messages(c1.id, limit=2)
    assert [m.content for m in recent_two] == ["Follow up question?", "See lines 10-20"]

    # Insert system role and blank-content user message to verify history_for_pipeline filtering (kills L105 and->or)
    from app.models.chat_conversation import ChatMessageRecord

    db_session.add_all([
        ChatMessageRecord(id=uuid.uuid4(), conversation_id=c1.id, role="system", content="sys note", mode="normal"),
        ChatMessageRecord(id=uuid.uuid4(), conversation_id=c1.id, role="user", content="", mode="normal"),
    ])
    db_session.commit()

    replay = chat_repo.history_for_pipeline(c1.id)
    assert replay == [
        {"role": "user", "content": "How does login work?"},
        {"role": "assistant", "content": "Via JWT tokens"},
        {"role": "user", "content": "Follow up question?"},
        {"role": "assistant", "content": "See lines 10-20"},
    ]

    # Deleting c1 removes c1 messages without touching c2
    chat_repo.append_exchange(c2, "Keep me", {"answer": "Kept"}, mode="normal")
    chat_repo.delete_conversation(c1)
    assert chat_repo.get_owned_conversation(c1.id, u1.id, r1.id) is None
    assert chat_repo.list_messages(c1.id) == []
    assert len(chat_repo.list_messages(c2.id)) == 2
    assert HISTORY_REPLAY_LIMIT == 20


# ---------------------------------------------------------------------------
# app.services.repository_metadata_service
# ---------------------------------------------------------------------------


def test_repository_metadata_service_extracts_all_manifests(db_session: Session):
    _, _, r1, r2 = _seed_user_and_two_repos(db_session, "meta")

    # Non-session returns [] cleanly
    assert extract_repository_dependencies(r1.id, object()) == []  # type: ignore[arg-type]
    # Repo without manifests returns []
    assert extract_repository_dependencies(r2.id, db_session) == []

    manifests = [
        ("package.json", json.dumps({"dependencies": {"react": "^19.0.0"}, "devDependencies": {"vitest": "^4.1.0"}})),
        ("requirements.txt", "\n# comment\n-r base.txt\nhttps://example.com/pkg.whl\nfastapi>=0.110.0\npytest\n"),
        ("pyproject.toml", '[project]\ndependencies = ["pydantic>=2.0", "httpx[http2]>=0.27"]\n[tool.poetry.dependencies]\npython = "^3.12"\nuvicorn = {version = "^0.30"}\nsqlalchemy = "^2.0"\n'),
        ("go.mod", "module example.com/app\n)\nrequire onlytwo\nrequire github.com/gin-gonic/gin v1.9.1\n// comment.org/fake v0.0.1\nplainmod v1.0.0\n\tgolang.org/x/sync v0.7.0\n\tdotonly.pkg v1.2.3\n\tslashonly/pkg v2.0.0\n"),
        ("Cargo.toml", 'top_key = "0.0"\n[package]\nname = "demo"\n[dependencies]\nserde = "1.0"\n[dev-dependencies]\ntokio = "1.0"\n'),
        ("Pipfile", '\n# comment = 1\n[packages\nnot_a_dep = "1"\n[packages]\n# ignored = "9"\ndjango = "==5.0"\nbadval = "1.0]"\n[dev-packages]\nruff = "*"\n[requires]\npython_version = "3.12"\n'),
    ]
    vec = [0.0] * 768
    for idx, (path, content) in enumerate(manifests):
        rf = RepositoryFile(
            repository_id=r1.id,
            path=path,
            language="text",
            size_bytes=len(content),
            line_count=max(1, len(content.splitlines())),
            content_hash=f"hash_{idx}",
        )
        db_session.add(rf)
        db_session.flush()
        db_session.add(
            CodeChunk(
                repository_id=r1.id,
                file_id=rf.id,
                symbol_id=None,
                content=content,
                token_count=10,
                embedding=vec,
                start_line=1,
                end_line=max(1, len(content.splitlines())),
                content_hash=f"chash_{idx}",
            )
        )
    db_session.commit()

    deps = extract_repository_dependencies(r1.id, db_session)
    by_tuple = {(d.ecosystem, d.name, d.version) for d in deps}

    assert ("npm", "react", "^19.0.0") in by_tuple
    assert ("npm", "vitest", "^4.1.0") in by_tuple
    assert ("pip", "fastapi", ">=0.110.0") in by_tuple
    assert ("pip", "pytest", "*") in by_tuple
    assert ("pip", "pydantic", ">=2.0") in by_tuple
    assert ("pip", "uvicorn", "^0.30") in by_tuple
    assert ("pip", "sqlalchemy", "^2.0") in by_tuple
    assert ("pip", "django", "==5.0") in by_tuple
    assert ("pip", "badval", "1.0]") in by_tuple
    assert ("pip", "ruff", "*") in by_tuple
    assert all(not d.name.startswith("#") for d in deps)
    assert ("gomod", "github.com/gin-gonic/gin", "v1.9.1") in by_tuple
    assert ("gomod", "golang.org/x/sync", "v0.7.0") in by_tuple
    assert ("gomod", "dotonly.pkg", "v1.2.3") in by_tuple
    assert ("gomod", "slashonly/pkg", "v2.0.0") in by_tuple
    assert ("cargo", "serde", "1.0") in by_tuple
    # Non-dependency sections & comments must NOT leak into dependencies
    assert all(d.name != "python" for d in deps)
    assert all(d.name != "tokio" for d in deps)
    assert all(d.name != "python_version" for d in deps)
    assert all(d.name != "top_key" for d in deps)
    assert all(d.name != "name" for d in deps)
    assert all(d.name != "not_a_dep" for d in deps)
    assert all(d.name != "plainmod" for d in deps)
    assert all(d.name != "onlytwo" for d in deps)
    assert all("comment.org" not in d.name for d in deps)

    # DB query exception returns [] (not None)
    class ExplodingSession(Session):
        def query(self, *args, **kwargs):
            raise RuntimeError("db exploded")

    assert extract_repository_dependencies(r1.id, ExplodingSession()) == []
