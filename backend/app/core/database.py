"""SQLAlchemy engine, session dependency, and declarative base.

Models and migrations remain Om's responsibility; this file only provides the
shared application infrastructure they will use.
"""

import asyncio
from collections.abc import AsyncGenerator, Callable, Generator
import logging
import os
import re
from typing import Any, TypeVar
import urllib.parse

from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import get_settings, is_managed_cloud_postgres_host

logger = logging.getLogger(__name__)
settings = get_settings()


def _sanitize_db_url(url: str) -> str:
    """Remove user credentials from database URL for safe logging."""
    if not url:
        return ""
    return re.sub(r"://([^:]+):([^@]+)@", r"://\1:[REDACTED]@", url)


def normalize_sync_database_url(url: str) -> str:
    """Normalize database URL for SQLAlchemy 2.0 with psycopg3 driver.

    Handles Supabase, Azure, Heroku, RDS, Neon, and cloud Postgres URLs starting
    with 'postgres://' or 'postgresql://' (without explicit driver specification),
    and enforces sslmode=require on managed cloud Postgres hosts when omitted.
    """
    if not url:
        return ""
    clean = url.strip()
    if clean.startswith("postgres://"):
        clean = "postgresql+psycopg://" + clean[len("postgres://"):]
    elif clean.startswith("postgresql://") and not clean.startswith("postgresql+"):
        clean = "postgresql+psycopg://" + clean[len("postgresql://"):]
    parsed = urllib.parse.urlparse(clean)
    hostname = (parsed.hostname or "").lower()
    has_sslmode = "sslmode" in urllib.parse.parse_qs(parsed.query.lower(), keep_blank_values=True)
    if is_managed_cloud_postgres_host(hostname) and not has_sslmode:
        sep = "&" if "?" in clean else "?"
        clean = f"{clean}{sep}sslmode=require"
    return clean


def _get_role_pool_size() -> tuple[int, int]:
    """Calculate connection budget per service role (ISS-032).

    Sizing:
    - api: settings.db_pool_size (default 20), overflow 10
    - sync_worker / webhook_worker / runner: pool 5, overflow 2
    - migrate: pool 1, overflow 0
    Ensures total cluster connections stay <= 80% of managed Postgres limits (max 100).
    """
    role = os.getenv("SERVICE_ROLE", "api").strip().lower()
    if role in ("sync_worker", "webhook_worker", "runner"):
        return min(settings.db_pool_size, 5), min(settings.db_max_overflow, 2)
    if role == "migrate":
        return 1, 0
    return settings.db_pool_size, settings.db_max_overflow


def _build_db_kwargs(url: str) -> dict[str, Any]:
    """Construct engine kwargs tailored for local, Supabase, Azure, or SQLite databases."""
    kwargs: dict[str, Any] = {"pool_pre_ping": True}
    is_memory_sqlite = url.startswith("sqlite") and (":memory:" in url or url in ("sqlite://", "sqlite:///"))
    if not is_memory_sqlite:
        pool_sz, max_ovf = _get_role_pool_size()
        kwargs.update(
            {
                "pool_size": pool_sz,
                "max_overflow": max_ovf,
                "pool_timeout": settings.db_pool_timeout,
                "pool_recycle": settings.db_pool_recycle,
            }
        )
    if not url.startswith("sqlite"):
        connect_args: dict[str, Any] = {}
        # Supabase Transaction Pooler (port 6543 / Supavisor / pgbouncer):
        # Disable prepared statement caching to prevent 'prepared statement already exists' collisions.
        if ":6543" in url:
            connect_args["prepare_threshold"] = None
        if connect_args:
            kwargs["connect_args"] = connect_args
    return kwargs


_normalized_database_url = normalize_sync_database_url(settings.database_url)
db_kwargs: dict[str, Any] = _build_db_kwargs(_normalized_database_url)

engine = create_engine(_normalized_database_url, **db_kwargs)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _resolve_async_database_url(sync_url: str) -> str:
    """Resolve an async-compatible SQLAlchemy URL from a synchronous URL."""
    norm = normalize_sync_database_url(sync_url)
    if norm.startswith("postgresql+psycopg_async://") or norm.startswith("postgresql+asyncpg://"):
        return norm
    if norm.startswith("postgresql+psycopg://"):
        return norm.replace("postgresql+psycopg://", "postgresql+psycopg_async://", 1)
    if norm.startswith("postgresql://"):
        return norm.replace("postgresql://", "postgresql+psycopg_async://", 1)
    return norm


def _create_safe_async_engine(
    sync_url: str, kwargs: dict[str, Any]
) -> tuple[AsyncEngine | None, async_sessionmaker[AsyncSession] | None]:
    """Create the async SQLAlchemy engine safely without crashing on synchronous sqlite test URLs."""
    norm_sync = normalize_sync_database_url(sync_url)
    if norm_sync.startswith("sqlite") and "+aiosqlite" not in norm_sync:
        logger.debug("async_engine_skipped_for_sync_sqlite")
        return None, None
    async_url = _resolve_async_database_url(norm_sync)
    async_kwargs = dict(kwargs)
    if "pool_size" in async_kwargs:
        async_kwargs["pool_size"] = max(5, settings.db_pool_size // 2)
        async_kwargs["max_overflow"] = max(2, settings.db_max_overflow // 2)
    if ":6543" in async_url:
        c_args = dict(async_kwargs.get("connect_args", {}))
        c_args["prepare_threshold"] = None
        async_kwargs["connect_args"] = c_args
    try:
        eng = create_async_engine(async_url, **async_kwargs)
        maker = async_sessionmaker(eng, expire_on_commit=False)
        return eng, maker
    except Exception as exc:
        safe_url = _sanitize_db_url(async_url)
        logger.warning(
            "async_engine_primary_driver_failed",
            extra={"url": safe_url, "error": str(exc)},
        )
        # Fallback to standard psycopg dialect if psycopg_async alias is unavailable
        try:
            fallback_url = norm_sync.replace("postgresql://", "postgresql+psycopg://", 1)
            eng = create_async_engine(fallback_url, **async_kwargs)
            maker = async_sessionmaker(eng, expire_on_commit=False)
            return eng, maker
        except Exception as fb_exc:
            logger.error(
                "async_database_init_failed",
                extra={"url": _sanitize_db_url(fallback_url), "error": str(fb_exc)},
            )
            return None, None


_async_database_url = _resolve_async_database_url(_normalized_database_url)
async_engine, AsyncSessionLocal = _create_safe_async_engine(_normalized_database_url, db_kwargs)
async_session_factory = AsyncSessionLocal


class Base(DeclarativeBase):
    """Base class for SQLAlchemy models owned by the database module."""


def get_db() -> Generator[Session, None, None]:
    """Yield a database session and guarantee it is closed afterwards."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _is_sqlite_or_mock_session(db: Any) -> bool:
    if db is None or getattr(db, "_is_mock_db", False) is True:
        return True
    bind = getattr(db, "bind", None)
    if bind is None:
        return True
    dialect = getattr(bind, "dialect", None)
    return getattr(dialect, "name", "") == "sqlite"


_T = TypeVar("_T")


async def run_db(db: Any, fn: Callable[..., _T], /, *args: Any, **kwargs: Any) -> _T:
    """Execute a synchronous SQLAlchemy helper off the event loop for Postgres, inline for SQLite/mocks."""
    if _is_sqlite_or_mock_session(db):
        return fn(*args, **kwargs)
    return await asyncio.to_thread(fn, *args, **kwargs)


async def get_db_async() -> AsyncGenerator[AsyncSession, None]:
    """Yield an asynchronous database session when AsyncSessionLocal is configured (GAP-07)."""
    if AsyncSessionLocal is None:
        raise RuntimeError("AsyncSessionLocal is not configured for the active database URL.")
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()
