"""Serialized Alembic migration runner using PostgreSQL advisory locks."""

from __future__ import annotations

import argparse
from collections.abc import Callable
import logging
import os
import subprocess
import sys

from sqlalchemy import create_engine, text

from app.core.database import normalize_sync_database_url

logger = logging.getLogger(__name__)

# Deterministic 64-bit advisory lock key for release migrations
ADVISORY_LOCK_ID = 72481901


def _default_alembic_runner(cmd: list[str]) -> int:
    proc = subprocess.run(cmd, check=False, timeout=600)
    return int(proc.returncode)


def run_alembic_upgrade(
    alembic_config_path: str = "backend/alembic.ini",
    *,
    database_url: str | None = None,
    runner: Callable[[list[str]], int] | None = None,
) -> int:
    """Acquire a PostgreSQL session advisory lock (when on Postgres) and run alembic upgrade head."""
    raw_url = (database_url if database_url is not None else os.environ.get("DATABASE_URL", "")).strip()
    exec_runner = runner or _default_alembic_runner
    cmd = [sys.executable, "-m", "alembic", "-c", alembic_config_path, "upgrade", "head"]

    if "postgres" not in raw_url.lower():
        return exec_runner(cmd)

    sync_url = normalize_sync_database_url(raw_url)
    engine = create_engine(sync_url, pool_pre_ping=True)
    try:
        with engine.connect() as conn:
            conn.execute(
                text("SELECT pg_advisory_lock(:lock_id)"),
                {"lock_id": ADVISORY_LOCK_ID},
            )
            conn.commit()
            try:
                return exec_runner(cmd)
            finally:
                try:
                    conn.execute(
                        text("SELECT pg_advisory_unlock(:lock_id)"),
                        {"lock_id": ADVISORY_LOCK_ID},
                    )
                    conn.commit()
                except Exception as unlock_exc:  # noqa: BLE001
                    logger.warning("Failed to release migration advisory lock: %s", unlock_exc)
    finally:
        engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Alembic upgrade head with PostgreSQL advisory lock.")
    parser.add_argument("alembic_config", nargs="?", default="backend/alembic.ini")
    args = parser.parse_args(argv)
    return run_alembic_upgrade(args.alembic_config)


if __name__ == "__main__":
    sys.exit(main())
