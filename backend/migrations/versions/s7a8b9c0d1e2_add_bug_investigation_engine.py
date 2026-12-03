"""Add bug investigation tables and finding verification columns (Phase 1 / E1).

Revision ID: s7a8b9c0d1e2
Revises: r6f7a8b9c0d1
Create Date: 2026-12-03 18:45:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "s7a8b9c0d1e2"
down_revision: Union[str, Sequence[str], None] = "r6f7a8b9c0d1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

JSONType = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
UUIDType = postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    op.create_table(
        "bug_investigations",
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column(
            "analysis_run_id",
            UUIDType,
            sa.ForeignKey("analysis_runs.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column(
            "repository_id",
            UUIDType,
            sa.ForeignKey("repositories.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            UUIDType,
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "parent_task_id",
            UUIDType,
            sa.ForeignKey("tasks.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("scope", JSONType, nullable=False),
        sa.Column("scope_hash", sa.String(64), nullable=False),
        sa.Column("base_revision", sa.String(64), nullable=True),
        sa.Column("head_revision", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="QUEUED"),
        sa.Column("current_stage", sa.String(32), nullable=True),
        sa.Column("policy", JSONType, nullable=False),
        sa.Column("recon", JSONType, nullable=True),
        sa.Column("checkpoint", JSONType, nullable=True),
        sa.Column("summary", JSONType, nullable=True),
        sa.Column("completeness", sa.Float, nullable=True),
        sa.Column("idempotency_key", sa.String(128), nullable=True),
        sa.Column("cancel_requested", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer, nullable=False, server_default="4"),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("lease_owner", sa.String(128), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("tokens_used", sa.Integer, nullable=False, server_default="0"),
        sa.Column("llm_calls", sa.Integer, nullable=False, server_default="0"),
        sa.Column("runner_seconds", sa.Float, nullable=False, server_default="0"),
        sa.Column("error_message", sa.Text, nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("mode IN ('offline','hybrid','deep')", name="ck_bug_inv_mode"),
    )
    op.create_index("ix_bug_inv_claim", "bug_investigations", ["status", "available_at"])
    op.create_index("ix_bug_inv_lease", "bug_investigations", ["status", "lease_expires_at"])
    op.create_index("ix_bug_inv_repo_created", "bug_investigations", ["repository_id", "created_at"])
    op.create_index(
        "uq_bug_inv_idem",
        "bug_investigations",
        ["user_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
        sqlite_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "uq_bug_inv_active",
        "bug_investigations",
        ["repository_id", "head_revision", "scope_hash", "mode"],
        unique=True,
        postgresql_where=sa.text("status IN ('QUEUED','RUNNING','RETRY','CANCEL_REQUESTED')"),
        sqlite_where=sa.text("status IN ('QUEUED','RUNNING','RETRY','CANCEL_REQUESTED')"),
    )

    op.create_table(
        "bug_investigation_stages",
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column(
            "investigation_id",
            UUIDType,
            sa.ForeignKey("bug_investigations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("stage", sa.String(32), nullable=False),
        sa.Column("iteration", sa.Integer, nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reason", sa.Text, nullable=True),
        sa.Column("attempt", sa.Integer, nullable=False, server_default="1"),
        sa.Column("output", JSONType, nullable=True),
        sa.Column("metrics", JSONType, nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("investigation_id", "stage", "iteration", name="uq_bug_stage_iter"),
    )

    op.create_table(
        "bug_hypotheses",
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column(
            "investigation_id",
            UUIDType,
            sa.ForeignKey("bug_investigations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "repository_id",
            UUIDType,
            sa.ForeignKey("repositories.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "finding_id",
            UUIDType,
            sa.ForeignKey("analysis_findings.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("rule_family", sa.String(64), nullable=False),
        sa.Column("category", sa.String(64), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("finding_class", sa.String(24), nullable=False),
        sa.Column("state", sa.String(24), nullable=False, server_default="DETECTED"),
        sa.Column("claim", sa.Text, nullable=False),
        sa.Column("file_path", sa.String(1024), nullable=False),
        sa.Column("start_line", sa.Integer, nullable=False),
        sa.Column("end_line", sa.Integer, nullable=False),
        sa.Column("symbol_qualname", sa.String(512), nullable=True),
        sa.Column("oracle", JSONType, nullable=True),
        sa.Column("plan", JSONType, nullable=True),
        sa.Column("confidence", sa.Float, nullable=False, server_default="0"),
        sa.Column("priority_score", sa.Integer, nullable=True),
        sa.Column("evidence_hash", sa.String(64), nullable=True),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("investigation_id", "fingerprint", name="uq_bug_hyp_fp"),
    )
    op.create_index("ix_bug_hyp_repo_fp", "bug_hypotheses", ["repository_id", "fingerprint"])
    op.create_index("ix_bug_hyp_inv_state", "bug_hypotheses", ["investigation_id", "state"])

    op.create_table(
        "bug_hypothesis_transitions",
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column(
            "hypothesis_id",
            UUIDType,
            sa.ForeignKey("bug_hypotheses.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("from_state", sa.String(24), nullable=False),
        sa.Column("to_state", sa.String(24), nullable=False),
        sa.Column("rule_id", sa.String(16), nullable=False),
        sa.Column("evidence_ids", JSONType, nullable=False),
        sa.Column("actor", sa.String(16), nullable=False, server_default="engine"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_bug_trans_hyp", "bug_hypothesis_transitions", ["hypothesis_id", "created_at"])

    op.create_table(
        "bug_evidence",
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column(
            "hypothesis_id",
            UUIDType,
            sa.ForeignKey("bug_hypotheses.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("polarity", sa.String(12), nullable=False),
        sa.Column("decisive", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("deterministic", sa.Boolean, nullable=False),
        sa.Column("static_approximation", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("weight", sa.Float, nullable=False, server_default="0"),
        sa.Column("file_path", sa.String(1024), nullable=True),
        sa.Column("start_line", sa.Integer, nullable=True),
        sa.Column("start_col", sa.Integer, nullable=True),
        sa.Column("end_line", sa.Integer, nullable=True),
        sa.Column("end_col", sa.Integer, nullable=True),
        sa.Column("revision", sa.String(64), nullable=True),
        sa.Column("snippet", sa.Text, nullable=True),
        sa.Column("producer", sa.String(128), nullable=False),
        sa.Column("producer_version", sa.String(64), nullable=True),
        sa.Column("payload", JSONType, nullable=False),
        sa.Column("dedup_key", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("hypothesis_id", "dedup_key", name="uq_bug_evidence_dedup"),
    )
    op.create_index("ix_bug_evidence_hyp_kind", "bug_evidence", ["hypothesis_id", "kind"])

    op.create_table(
        "bug_reproductions",
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column(
            "hypothesis_id",
            UUIDType,
            sa.ForeignKey("bug_hypotheses.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("strategy", sa.String(24), nullable=False),
        sa.Column("test_path", sa.String(512), nullable=False),
        sa.Column("test_code", sa.Text, nullable=False),
        sa.Column("command", JSONType, nullable=False),
        sa.Column("outcome", sa.String(24), nullable=False),
        sa.Column("runs", JSONType, nullable=False),
        sa.Column("environment", JSONType, nullable=True),
        sa.Column("stdout_tail", sa.Text, nullable=True),
        sa.Column("stderr_tail", sa.Text, nullable=True),
        sa.Column("runner_workspace_id", sa.String(128), nullable=True),
        sa.Column("llm_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_bug_repro_hyp", "bug_reproductions", ["hypothesis_id", "created_at"])

    op.create_table(
        "bug_fix_proposals",
        sa.Column("id", UUIDType, primary_key=True),
        sa.Column(
            "hypothesis_id",
            UUIDType,
            sa.ForeignKey("bug_hypotheses.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("origin", sa.String(16), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="PROPOSED"),
        sa.Column("diff", sa.Text, nullable=False),
        sa.Column("diff_hash", sa.String(64), nullable=False),
        sa.Column("edit_blocks", JSONType, nullable=False),
        sa.Column("files", JSONType, nullable=False),
        sa.Column("root_cause", sa.Text, nullable=False),
        sa.Column("explanation", sa.Text, nullable=True),
        sa.Column("validation", JSONType, nullable=True),
        sa.Column(
            "task_id",
            UUIDType,
            sa.ForeignKey("tasks.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "decided_by",
            UUIDType,
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("hypothesis_id", "diff_hash", name="uq_bug_fix_diff"),
    )

    with op.batch_alter_table("analysis_findings") as batch_op:
        batch_op.add_column(sa.Column("verification_state", sa.String(24), nullable=True))
        batch_op.add_column(sa.Column("finding_class", sa.String(24), nullable=True))
        batch_op.add_column(sa.Column("evidence_level", sa.String(24), nullable=True))
        batch_op.add_column(sa.Column("priority_score", sa.Integer, nullable=True))
        batch_op.add_column(sa.Column("fingerprint", sa.String(64), nullable=True))

    op.create_index("ix_analysis_findings_repo_fp", "analysis_findings", ["repository_id", "fingerprint"])
    op.create_index(
        "ix_analysis_findings_repo_state",
        "analysis_findings",
        ["repository_id", "verification_state"],
    )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        quote = bind.dialect.identifier_preparer.quote
        for table in (
            "bug_investigations",
            "bug_investigation_stages",
            "bug_hypotheses",
            "bug_hypothesis_transitions",
            "bug_evidence",
            "bug_reproductions",
            "bug_fix_proposals",
        ):
            op.execute(f"ALTER TABLE {quote(table)} ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.drop_index("ix_analysis_findings_repo_state", table_name="analysis_findings")
    op.drop_index("ix_analysis_findings_repo_fp", table_name="analysis_findings")
    with op.batch_alter_table("analysis_findings") as batch_op:
        batch_op.drop_column("fingerprint")
        batch_op.drop_column("priority_score")
        batch_op.drop_column("evidence_level")
        batch_op.drop_column("finding_class")
        batch_op.drop_column("verification_state")

    op.drop_table("bug_fix_proposals")
    op.drop_index("ix_bug_repro_hyp", table_name="bug_reproductions")
    op.drop_table("bug_reproductions")
    op.drop_index("ix_bug_evidence_hyp_kind", table_name="bug_evidence")
    op.drop_table("bug_evidence")
    op.drop_index("ix_bug_trans_hyp", table_name="bug_hypothesis_transitions")
    op.drop_table("bug_hypothesis_transitions")
    op.drop_index("ix_bug_hyp_inv_state", table_name="bug_hypotheses")
    op.drop_index("ix_bug_hyp_repo_fp", table_name="bug_hypotheses")
    op.drop_table("bug_hypotheses")
    op.drop_table("bug_investigation_stages")
    op.drop_index("uq_bug_inv_active", table_name="bug_investigations")
    op.drop_index("uq_bug_inv_idem", table_name="bug_investigations")
    op.drop_index("ix_bug_inv_repo_created", table_name="bug_investigations")
    op.drop_index("ix_bug_inv_lease", table_name="bug_investigations")
    op.drop_index("ix_bug_inv_claim", table_name="bug_investigations")
    op.drop_table("bug_investigations")
