"""CPE jobs: run bulk certificate issue / PDF regeneration in the background.

Revision ID: 20261207_000000
Revises: 20261206_000000
Create Date: 2026-12-07 00:00:00
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261207_000000"
down_revision = "20261206_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    op.create_table(
        "cpe_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("event_id", sa.Integer(), sa.ForeignKey("events.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("done", sa.Integer(), nullable=False),
        sa.Column("counts", json_type, nullable=False),
        sa.Column("failures", json_type, nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("started_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("started_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("heartbeat_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("finished_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )
    op.create_index("ix_cpe_jobs_event_id", "cpe_jobs", ["event_id"])
    op.create_index(
        "uq_cpe_jobs_one_running_per_event", "cpe_jobs", ["event_id"], unique=True,
        postgresql_where=sa.text("status = 'running'"), sqlite_where=sa.text("status = 'running'"),
    )


def downgrade() -> None:
    op.drop_index("uq_cpe_jobs_one_running_per_event", table_name="cpe_jobs")
    op.drop_index("ix_cpe_jobs_event_id", table_name="cpe_jobs")
    op.drop_table("cpe_jobs")
