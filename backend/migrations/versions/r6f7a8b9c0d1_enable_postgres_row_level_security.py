"""Enable PostgreSQL row-level security on all application tables (SEC-06).

With RLS enabled and no policies defined, roles that do not own a table (for example
Supabase's ``anon`` and ``authenticated`` PostgREST roles) can read or write no rows,
so the tables stay protected if the Supabase Data API is ever turned on.

The backend is unaffected: it connects as the role that ran these migrations, which owns the
tables, and table owners bypass RLS unless FORCE ROW LEVEL SECURITY is set (it is not).

PostgreSQL only; on SQLite (unit tests) this migration does nothing.

Revision ID: r6f7a8b9c0d1
Revises: q5e6f7a8b9c0
Create Date: 2026-12-03 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "r6f7a8b9c0d1"
down_revision: str | Sequence[str] | None = "q5e6f7a8b9c0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SKIP_TABLES = frozenset({"alembic_version"})


def _application_tables(bind: sa.engine.Connection) -> list[str]:
    """Tables in the connection's default schema, excluding Alembic's own bookkeeping table."""
    inspector = sa.inspect(bind)
    return sorted(t for t in inspector.get_table_names() if t not in _SKIP_TABLES)


def _set_rls(enabled: bool) -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    quote = bind.dialect.identifier_preparer.quote
    action = "ENABLE" if enabled else "DISABLE"
    for table in _application_tables(bind):
        op.execute(f"ALTER TABLE {quote(table)} {action} ROW LEVEL SECURITY")


def upgrade() -> None:
    """Enable RLS (deny-by-default for non-owner roles) on every application table."""
    _set_rls(True)


def downgrade() -> None:
    """Disable RLS on every application table."""
    _set_rls(False)
