"""Widen repositories.active_commit_sha from VARCHAR(40) to VARCHAR(64) for SHA-256 repos.

Revision ID: q5e6f7a8b9c0
Revises: p4d5e6f7a8b9
Create Date: 2026-12-03 10:20:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "q5e6f7a8b9c0"
down_revision: Union[str, Sequence[str], None] = "p4d5e6f7a8b9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Widen repositories.active_commit_sha to fit 64-character SHA-256 commit hashes."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    repo_columns = {col["name"] for col in inspector.get_columns("repositories")}
    if "active_commit_sha" in repo_columns:
        with op.batch_alter_table("repositories") as batch_op:
            batch_op.alter_column(
                "active_commit_sha",
                existing_type=sa.String(length=40),
                type_=sa.String(length=64),
                existing_nullable=True,
            )
    else:
        op.add_column(
            "repositories",
            sa.Column("active_commit_sha", sa.String(length=64), nullable=True),
        )


def downgrade() -> None:
    """Revert repositories.active_commit_sha back to String(40)."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    repo_columns = {col["name"] for col in inspector.get_columns("repositories")}
    if "active_commit_sha" in repo_columns:
        with op.batch_alter_table("repositories") as batch_op:
            batch_op.alter_column(
                "active_commit_sha",
                existing_type=sa.String(length=64),
                type_=sa.String(length=40),
                existing_nullable=True,
            )
