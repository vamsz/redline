"""agents + agent_runs (AI that investigates on its own), and evidence charts / timing on analyst answers

Revision ID: 0022
"""
import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"


def upgrade():
    op.create_table(
        "agents",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("org_id", sa.Uuid(), sa.ForeignKey("orgs.id"), nullable=False, index=True),
        sa.Column("program_id", sa.Uuid(), sa.ForeignKey("programs.id"), nullable=False, index=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("instruction", sa.Text(), nullable=False),
        sa.Column("trigger", sa.String(16), nullable=False),
        sa.Column("hour_utc", sa.Integer(), nullable=False, server_default="6"),
        sa.Column("only_flagged", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("notify", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_by", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "agent_runs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("agent_id", sa.Uuid(), sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("runs.id", ondelete="SET NULL"), index=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="queued"),
        sa.Column("reply", sa.Text(), nullable=False, server_default=""),
        sa.Column("trace", sa.JSON()),
        sa.Column("citations", sa.JSON()),
        sa.Column("evidence", sa.JSON()),
        sa.Column("provider", sa.String(16), nullable=False, server_default=""),
        sa.Column("model", sa.String(200), nullable=False, server_default=""),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("seconds", sa.Float()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, index=True),
    )
    op.add_column("analyst_messages", sa.Column("evidence", sa.JSON()))
    op.add_column("analyst_messages", sa.Column("seconds", sa.Float()))


def downgrade():
    op.drop_column("analyst_messages", "seconds")
    op.drop_column("analyst_messages", "evidence")
    op.drop_table("agent_runs")
    op.drop_table("agents")
