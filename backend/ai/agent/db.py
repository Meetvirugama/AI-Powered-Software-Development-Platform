"""
Database session execution helper for Agent tools.
Enables tools to run queries seamlessly across sync Session, AsyncSession, or sessionmaker.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Any

logger = logging.getLogger(__name__)

# Optional override hook for tests; falls back to app.core.database.SessionLocal when None.
SessionLocal: Any = None


def _get_session_local() -> Any:
    if SessionLocal is not None:
        return SessionLocal
    from app.core.database import SessionLocal as _DefaultSessionLocal

    return _DefaultSessionLocal


def _resolve_bind(db: Any) -> Any:
    bind = getattr(db, "bind", None)
    if bind is not None:
        return bind
    get_bind = getattr(db, "get_bind", None)
    if callable(get_bind):
        try:
            return get_bind()
        except Exception as exc:  # noqa: BLE001
            logger.debug("resolve_bind_fallback_skipped", extra={"error": str(exc)})
            return None
    return None


def _is_mock_or_sqlite_session(db: Any) -> bool:
    if db is None or getattr(db, "_is_mock_db", False) is True:
        return True
    if type(db).__module__.startswith("unittest.mock"):
        return True
    bind = _resolve_bind(db)
    if bind is None:
        return True
    dialect = getattr(bind, "dialect", None)
    dialect_name = getattr(dialect, "name", None)
    return bool(not isinstance(dialect_name, str) or dialect_name == "sqlite")


def should_use_inline_session(db: Any) -> bool:
    """Return True when queries must execute inline on ``db`` rather than a pooled session.

    Uses the caller's session directly for mock/SQLite sessions and for Sessions pinned
    to a single ``sqlalchemy.engine.Connection`` (such as transactional test fixtures on
    PostgreSQL where a separate connection cannot see uncommitted rows).
    """
    if _is_mock_or_sqlite_session(db):
        return True
    try:
        from sqlalchemy.engine import Connection

        if isinstance(_resolve_bind(db), Connection):
            return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("inline_session_connection_check_skipped", extra={"error": str(exc)})
    return False


def resolve_sync_session_factory(db: Any, *, override_factory: Any = None) -> Any:
    """Resolve the sync session factory matching ``db``'s engine, respecting test hooks."""
    if override_factory is not None:
        return override_factory
    if SessionLocal is not None:
        return SessionLocal
    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import sessionmaker
    from app.core.database import SessionLocal as _DefaultSessionLocal, engine as _default_engine

    bind = _resolve_bind(db)
    if isinstance(bind, Engine) and bind is not _default_engine:
        return sessionmaker(autocommit=False, autoflush=False, bind=bind)
    return _DefaultSessionLocal


def _extract_results(res: Any, *, scalar_one: bool) -> Any:
    scalars = getattr(res, "scalars", None)
    if callable(scalars):
        return scalars().first() if scalar_one else list(scalars().all())
    if scalar_one:
        return getattr(res, "scalar_one_or_none", lambda: None)()
    return list(getattr(res, "all", list)())


def _execute_in_isolated_sync_session(session_factory: Any, stmt: Any, *, scalar_one: bool) -> Any:
    with session_factory() as isolated_db:
        res = isolated_db.execute(stmt)
        out = _extract_results(res, scalar_one=scalar_one)
        expunge_all = getattr(isolated_db, "expunge_all", None)
        if callable(expunge_all):
            try:
                expunge_all()
            except Exception as exc:  # noqa: BLE001
                logger.debug("isolated_session_expunge_skipped", extra={"error": str(exc)})
        return out


async def run_db_query(db: Any, stmt: Any, scalar_one: bool = False) -> Any:
    """
    Execute a SQLAlchemy statement against any provided DB handle.

    Supports:
    - Async sessionmaker (e.g. ``AsyncSessionLocal``)
    - Active ``AsyncSession``
    - Sync sessionmaker (e.g. ``SessionLocal``)
    - Active sync ``Session`` (using an isolated short-lived ``SessionLocal()`` inside
      ``asyncio.to_thread`` for non-SQLite/non-mock sessions so ``wait_for`` cancellations
      cannot corrupt the caller's request session)
    """
    if db is None:
        return None if scalar_one else []

    # Case 1: Callable sessionmaker
    if callable(db) and not hasattr(db, "execute"):
        session_factory = db
        try:
            candidate = session_factory()
            if hasattr(candidate, "__aenter__"):
                async with candidate as s:
                    res = await s.execute(stmt)
                    return _extract_results(res, scalar_one=scalar_one)
            elif hasattr(candidate, "__enter__"):
                is_local = should_use_inline_session(candidate)
                candidate.__exit__(None, None, None)
                if is_local:
                    with session_factory() as s:
                        res = s.execute(stmt)
                        return _extract_results(res, scalar_one=scalar_one)
                return await asyncio.to_thread(
                    _execute_in_isolated_sync_session,
                    session_factory,
                    stmt,
                    scalar_one=scalar_one,
                )
        except (TypeError, AttributeError, RuntimeError) as exc:
            logger.debug("candidate_session_execution_fallback", extra={"error": str(exc)})

    # Case 2: Active session instance
    if hasattr(db, "execute"):
        execute_fn = db.execute
        if inspect.iscoroutinefunction(execute_fn):
            res = await db.execute(stmt)
            return _extract_results(res, scalar_one=scalar_one)

        if should_use_inline_session(db):
            res = db.execute(stmt)
            return _extract_results(res, scalar_one=scalar_one)

        # SYNC-018: Use an isolated short-lived SessionLocal() inside to_thread for Postgres
        # so asyncio.wait_for timeouts never leave a worker thread mutating the request Session.
        session_factory = resolve_sync_session_factory(db)
        return await asyncio.to_thread(
            _execute_in_isolated_sync_session,
            session_factory,
            stmt,
            scalar_one=scalar_one,
        )

    return None if scalar_one else []
