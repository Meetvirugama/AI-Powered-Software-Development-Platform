"""Enable PostgreSQL Row-Level Security (RLS) on all application tables (SEC-06).

Prevents unauthenticated/low-privilege Supabase PostgREST roles (``anon`` and
``authenticated``) from reading or mutating tables by default if the Supabase
Data API is enabled, while allowing SQLAlchemy table-owner / service-role
connections to continue operating normally.

Revision ID: r6f7a8b9c0d1
Revises: q5e6f7a8b9c0
Create Date: 2026-12-03 18:50:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "r6f7a8b9c0d1"
down_revision: Union[str, Sequence[str], None] = "q5e6f7a8b9c0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

APPLICATION_TABLES: tuple[str, ...] = (
    "users",
    "github_installations",
    "repositories",
    "repository_files",
    "code_symbols",
    "symbol_edges",
    "sync_jobs",
    "code_chunks",
    "memory_entries",
    "analysis_runs",
    "analysis_findings",
    "pull_requests",
    "github_issues",
    "tasks",
    "task_plans",
    "task_approvals",
    "workspaces",
    "task_executions",
    "tool_invocations",
    "test_runs",
    "repair_attempts",
    "verification_results",
    "task_checkpoints",
    "task_events",
    "task_pull_requests",
    "github_webhook_events",
    "chat_conversations",
    "chat_messages",
)


def _set_row_level_security(enabled: bool) -> None:
    """Toggle PostgreSQL RLS across application tables; no-op on non-Postgres dialects."""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    existing_tables = set(sa.inspect(bind).get_table_names())
    action = "ENABLE" if enabled else "DISABLE"
    for table_name in APPLICATION_TABLES:
        if table_name in existing_tables:
            op.execute(f'ALTER TABLE "{table_name}" {action} ROW LEVEL SECURITY;')


def upgrade() -> None:
    """Enable PostgreSQL Row-Level Security on all application tables."""
    _set_row_level_security(True)


def downgrade() -> None:
    """Disable PostgreSQL Row-Level Security on all application tables."""
    _set_row_level_security(False)
