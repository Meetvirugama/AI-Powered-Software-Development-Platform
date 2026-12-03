"""TDD tests for Phase 3.2: Reembedding streaming, scanner/reviewer fixes, webhook pruning, FailureDiagnoser wiring."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


def test_reembedding_migration_streams_chunks_in_bounded_batches():
    """P3.2: ReembeddingMigrationManager reads existing v1 chunks in paginated batches."""
    from indexer.incremental import ReembeddingMigrationManager, ReembeddingProgress

    repo_id = uuid4()
    file_id = uuid4()
    row_a = (uuid4(), repo_id, file_id, None, "a", "a", 1, [0.1, 0.2], 1, 1, "h1", "{}")
    row_b = (uuid4(), repo_id, file_id, None, "b", "b", 1, [0.1, 0.2], 2, 2, "h2", "{}")
    row_c = (uuid4(), repo_id, file_id, None, "c", "c", 1, [0.1, 0.2], 3, 3, "h3", "{}")

    executed_sqls: list[tuple[str, dict]] = []

    async def fake_execute(stmt, params=None):
        sql = str(stmt)
        p = dict(params or {})
        executed_sqls.append((sql, p))
        if "SELECT id, repository_id, file_id" in sql:
            assert "LIMIT" in sql.upper() and "OFFSET" in sql.upper()
            offset = p.get("offset", 0)
            limit = p.get("limit", 500)
            all_rows = [row_a, row_b, row_c]
            return SimpleNamespace(fetchall=lambda: all_rows[offset : offset + limit])
        if "SELECT active_index_generation" in sql:
            return SimpleNamespace(first=lambda: ("gen-1",))
        return SimpleNamespace(fetchall=lambda: [], first=lambda: None)

    mgr = ReembeddingMigrationManager(db_session=MagicMock(), embedding_service=MagicMock())
    mgr._indexer._execute = fake_execute
    mgr._indexer._execute_batch = AsyncMock()
    mgr._indexer._commit = AsyncMock()
    mgr._indexer._rollback = AsyncMock()
    mgr._progress_by_repo[repo_id] = ReembeddingProgress(
        repository_id=repo_id, status="STAGED_VALIDATED", staged_generation="gen-v2"
    )
    mgr._staged_chunks_by_repo[repo_id] = {
        "a.py": [
            {
                "id": uuid4(),
                "repo_id": repo_id,
                "file_id": file_id,
                "symbol_id": None,
                "content": "a",
                "code_search_text": "a",
                "tokens": 1,
                "embedding": "[0.1,0.2]",
                "start": 1,
                "end": 1,
                "hash": "h1",
                "metadata": "{}",
            }
        ]
    }

    progress = asyncio.run(mgr.activate_v2(repo_id, batch_size=2))
    assert progress.status == "ACTIVE"
    assert len(mgr._v1_backup_by_repo[repo_id]) == 3
    select_calls = [s for s, _ in executed_sqls if "SELECT id, repository_id, file_id" in s]
    assert len(select_calls) == 2


def test_static_reviewer_parses_empty_ruff_stdout_as_empty_list():
    """P3.2: StaticReviewer treats empty ruff stdout as empty list [], not dict {}."""
    from review.static_reviewer import StaticReviewer

    reviewer = StaticReviewer()
    findings = reviewer._parse_scanner_output(
        scanner="ruff",
        stdout="",
        stderr="",
        returncode=0,
        cleaned_targets=["app/main.py"],
    )
    assert findings == []


def test_rust_impl_trait_for_type_extracts_implemented_type():
    """P3.2: Rust `impl Trait for Type` binds methods to `Type`, not `Trait`."""
    from scanner.extractor import SymbolExtractor

    rust_src = (
        "trait Greeter {\n"
        "    fn greet(&self);\n"
        "}\n"
        "struct Person {}\n"
        "impl Greeter for Person {\n"
        "    fn greet(&self) {}\n"
        "}\n"
    )
    extractor = SymbolExtractor()
    file_info = SimpleNamespace(language="Rust", path="src/lib.rs", relative_path="src/lib.rs", is_binary=False)
    symbols = extractor.extract(file_info, rust_src, file_id=uuid4())
    person_sym = next((s for s in symbols if s.name == "Person" and s.kind == "class"), None)
    assert person_sym is not None
    impl_method = next((s for s in symbols if s.name == "greet" and s.start_line >= 5), None)
    assert impl_method is not None
    assert impl_method.parent_id == person_sym.id


def test_scanner_graph_ignored_keywords_contains_clean_abs():
    """P3.2: _IGNORED_CALL_KEYWORDS contains 'abs' cleanly without leading whitespace typo."""
    from scanner.graph import _IGNORED_CALL_KEYWORDS

    assert "abs" in _IGNORED_CALL_KEYWORDS
    assert " abs" not in _IGNORED_CALL_KEYWORDS


def test_webhook_event_repository_prune_old_events_deletes_only_old_terminal():
    """P3.2: WebhookEventRepository.prune_old_events removes terminal events older than retention_days."""
    from app.models.base import Base
    from app.models.webhook_event import GitHubWebhookEvent, WebhookEventStatus
    from app.repositories.webhook_event_repository import WebhookEventRepository

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(engine, "connect")
    def _pragma(dbapi_conn, _rec):
        dbapi_conn.create_function("to_tsvector", 2, lambda _c, t: t or "", deterministic=True)

    import app.models  # noqa: F401

    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = SessionLocal()

    old_ts = datetime.now(timezone.utc) - timedelta(days=45)
    recent_ts = datetime.now(timezone.utc) - timedelta(days=2)

    old_done = GitHubWebhookEvent(
        delivery_id="del-old-done",
        event_type="push",
        status=WebhookEventStatus.SUCCEEDED,
        payload={},
        created_at=old_ts,
        updated_at=old_ts,
    )
    old_dead = GitHubWebhookEvent(
        delivery_id="del-old-dead",
        event_type="push",
        status=WebhookEventStatus.DEAD_LETTER,
        payload={},
        created_at=old_ts,
        updated_at=old_ts,
    )
    old_pending = GitHubWebhookEvent(
        delivery_id="del-old-pending",
        event_type="push",
        status=WebhookEventStatus.PENDING,
        payload={},
        created_at=old_ts,
        updated_at=old_ts,
    )
    recent_done = GitHubWebhookEvent(
        delivery_id="del-recent-done",
        event_type="push",
        status=WebhookEventStatus.SUCCEEDED,
        payload={},
        created_at=recent_ts,
        updated_at=recent_ts,
    )
    session.add_all([old_done, old_dead, old_pending, recent_done])
    session.commit()

    repo = WebhookEventRepository(session)
    deleted = repo.prune_old_events(retention_days=30)
    assert deleted == 2
    assert repo.get_by_delivery_id("del-old-done") is None
    assert repo.get_by_delivery_id("del-old-dead") is None
    assert repo.get_by_delivery_id("del-old-pending") is not None
    assert repo.get_by_delivery_id("del-recent-done") is not None


def test_bounded_repair_loop_wires_failure_diagnoser(tmp_path: Path):
    """P3.2: BoundedRepairLoop instantiates and runs FailureDiagnoser on raw test failures."""
    from ai.services.bounded_repair_loop import BoundedRepairLoop
    from ai.services.failure_diagnoser import FailureDiagnoser
    from sandbox.workspace_manager import WorkspaceManager

    wm = WorkspaceManager(base_workspaces_dir=tmp_path)
    loop = BoundedRepairLoop(workspace_manager=wm)
    assert isinstance(getattr(loop, "failure_diagnoser", None), FailureDiagnoser)

    pytest_output = (
        "_______ test_auth _______\n"
        "app/auth.py:12: in login\n"
        "    assert token is not None\n"
        "E   AssertionError: expected JWT token\n"
    )
    diagnosis = loop._diagnose_failures(pytest_output, framework="pytest")
    assert diagnosis.failures
    assert any(f.suggested_action for f in diagnosis.failures)
