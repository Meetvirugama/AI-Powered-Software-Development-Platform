"""Phase 2 tests: CFG guard dominance, sanitizer typing, function summaries, and execution path slicing."""

from __future__ import annotations

import uuid

import pytest

from app.models.code_chunk import CodeChunk
from app.models.code_symbol import CodeSymbol
from app.models.github_installation import GitHubInstallation
from app.models.repository import Repository, SyncStatus
from app.models.repository_file import RepositoryFile
from app.models.symbol_edge import SymbolEdge
from app.models.user import User
from app.services.investigation.stages.execution_paths import ExecutionPathService, detect_entry_point
from scanner.cfg_guards import guard_dominance
from scanner.function_summaries import compose_call_with_summary, summarize_file
from scanner.taint_analyzer import TaintAnalyzer, TaintNode
from scanner.taint_specs import classify_sanitizer


def test_guard_dominance_early_return_all_paths():
    """T5: early-return null guard dominates all subsequent lines in the function."""
    code = """
def load_user(user):
    if user is None:
        return None
    name = user.name
    return name
"""
    res = guard_dominance(code, target_line=5, variable="user", category="null_safety")
    assert res.dominance == "ALL_PATHS"
    assert res.guarded_variable == "user"


def test_guard_dominance_conditional_and_inside_none_branch():
    """T6: nested conditional guard is SOME_PATHS, and dereference inside `if x is None` is NONE."""
    code = """
def process(user, flag):
    if flag:
        if user is not None:
            ok = True
        else:
            return user.id
    return user.name
"""
    inside_none = guard_dominance(code, target_line=6, variable="user", category="null_safety")
    assert inside_none.dominance == "NONE"

    outside_nested = guard_dominance(code, target_line=7, variable="user", category="null_safety")
    assert outside_nested.dominance in ("NONE", "SOME_PATHS")

    some_branch_code = """
def process2(user, flag):
    if flag:
        if user is None:
            return None
    return user.name
"""
    partial = guard_dominance(some_branch_code, target_line=6, variable="user", category="null_safety")
    assert partial.dominance == "SOME_PATHS"


def test_sanitizer_classification_and_fastapi_django_sources():
    assert classify_sanitizer("int", "sql_injection") == ("type_cast", True)
    assert classify_sanitizer("html.escape", "xss") == ("escaping", True)
    assert classify_sanitizer("html.escape", "sql_injection") == ("escaping", False)
    assert classify_sanitizer("os.path.realpath", "path_traversal") == ("path_normalization", True)
    assert classify_sanitizer("quote", "sql_injection") == ("parameterization", True)

    fastapi_code = """
from fastapi import Query
def search(q: str = Query(...)):
    cursor.execute(f"SELECT * FROM t WHERE name = '{q}'")
"""
    candidates = TaintAnalyzer().analyze_source(fastapi_code, file_path="app/api/search.py")
    assert any(c.vulnerability_type == "sql_injection" and not c.is_sanitized for c in candidates)


def test_function_summary_interprocedural_composition():
    code = """
def run_raw_sql(sql):
    cursor.execute(sql)
"""
    summaries = summarize_file(code, file_path="db/helper.py")
    callee = summaries["run_raw_sql"]
    assert callee.is_sink_wrapper is True
    assert "sql" in callee.param_to_sinks

    src = TaintNode(
        name="request.query_params",
        line=10,
        kind="source",
        expression="request.query_params['q']",
    )
    composed = compose_call_with_summary({0: src}, callee)
    assert len(composed) == 1
    assert composed[0].vulnerability_type == "sql_injection"
    assert composed[0].start_line == 10
    assert "Interprocedural flow" in composed[0].evidence


@pytest.mark.asyncio
async def test_execution_path_service_finds_entry_point_and_dead_code(db_session):
    """T8 & T9: Trace caller chain to FastAPI route (`is_dead_code=False`) and orphan (`is_dead_code=True`)."""
    user = User(id=uuid.uuid4(), github_id="gh-ep", login="ep_user", email="ep@example.com")
    db_session.add(user)
    db_session.flush()
    inst = GitHubInstallation(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id="inst-ep",
        account_login="ep_user",
        permissions={"contents": "read"},
    )
    db_session.add(inst)
    db_session.flush()
    repo = Repository(
        id=uuid.uuid4(),
        user_id=user.id,
        installation_id=inst.id,
        github_repo_id="repo-ep",
        owner="ep_user",
        name="ep-repo",
        default_branch="main",
        sync_status=SyncStatus.SYNCED,
    )
    db_session.add(repo)
    db_session.flush()

    route_file = RepositoryFile(
        id=uuid.uuid4(),
        repository_id=repo.id,
        path="app/api/routes.py",
        language="python",
        size_bytes=200,
        line_count=10,
        content_hash="h1",
    )
    svc_file = RepositoryFile(
        id=uuid.uuid4(),
        repository_id=repo.id,
        path="app/services/helper.py",
        language="python",
        size_bytes=200,
        line_count=20,
        content_hash="h2",
    )
    db_session.add_all([route_file, svc_file])
    db_session.flush()

    route_chunk = CodeChunk(
        id=uuid.uuid4(),
        repository_id=repo.id,
        file_id=route_file.id,
        token_count=12,
        embedding=[0.0] * 768,
        start_line=1,
        end_line=6,
        content='@router.get("/items")\ndef list_items():\n    return fetch_items()',
        content_hash="chk-1",
    )
    db_session.add(route_chunk)

    route_sym = CodeSymbol(
        id=uuid.uuid4(),
        repository_id=repo.id,
        file_id=route_file.id,
        name="list_items",
        kind="function",
        start_line=2,
        end_line=3,
        signature="def list_items():",
    )
    svc_sym = CodeSymbol(
        id=uuid.uuid4(),
        repository_id=repo.id,
        file_id=svc_file.id,
        name="fetch_items",
        kind="function",
        start_line=5,
        end_line=9,
        signature="def fetch_items():",
    )
    dead_sym = CodeSymbol(
        id=uuid.uuid4(),
        repository_id=repo.id,
        file_id=svc_file.id,
        name="unused_helper",
        kind="function",
        start_line=12,
        end_line=18,
        signature="def unused_helper():",
    )
    db_session.add_all([route_sym, svc_sym, dead_sym])
    db_session.flush()

    db_session.add(
        SymbolEdge(
            repository_id=repo.id,
            source_symbol_id=route_sym.id,
            target_symbol_id=svc_sym.id,
            edge_type="calls",
            resolution_status="resolved",
            confidence=0.95,
        )
    )
    db_session.commit()

    ep_svc = ExecutionPathService(db_session)
    reachable = await ep_svc.slice_for_symbol(
        repository_id=repo.id,
        target_file_path="app/services/helper.py",
        target_symbol_id=svc_sym.id,
    )
    assert reachable.is_dead_code is False
    assert reachable.entry_point is not None
    assert reachable.entry_point["framework"] == "fastapi"
    assert reachable.entry_point["route"] == "/items"
    assert any(n.name == "list_items" for n in reachable.backward_nodes)

    orphan = await ep_svc.slice_for_symbol(
        repository_id=repo.id,
        target_file_path="app/services/helper.py",
        target_symbol_id=dead_sym.id,
    )
    assert orphan.is_dead_code is True
    assert orphan.entry_point is None


def test_detect_entry_point_variants():
    assert detect_entry_point(symbol_name="main", file_path="app/cli.py")["framework"] == "cli"
    assert detect_entry_point(symbol_name="user_view", file_path="app/views.py", signature="def user_view(request):")["framework"] == "django"
