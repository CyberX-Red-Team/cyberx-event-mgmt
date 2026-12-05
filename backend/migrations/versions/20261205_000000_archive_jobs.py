"""Archive jobs: run the event archive cascade in the background with progress.

Revision ID: 20261205_000000
Revises: 20261203_040000
Create Date: 2026-12-05 00:00:00
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261205_000000"
down_revision = "20261203_040000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
    op.create_table(
        "archive_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("event_id", sa.Integer(), sa.ForeignKey("events.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("step", sa.String(40), nullable=True),
        sa.Column("progress", json_type, nullable=False),
        sa.Column("counts", json_type, nullable=True),
        sa.Column("failures", json_type, nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("started_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("started_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("heartbeat_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("finished_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )
    op.create_index("ix_archive_jobs_event_id", "archive_jobs", ["event_id"])
    op.create_index(
        "uq_archive_jobs_one_running_per_event", "archive_jobs", ["event_id"], unique=True,
        postgresql_where=sa.text("status = 'running'"), sqlite_where=sa.text("status = 'running'"),
    )


def downgrade() -> None:
    op.drop_index("uq_archive_jobs_one_running_per_event", table_name="archive_jobs")
    op.drop_index("ix_archive_jobs_event_id", table_name="archive_jobs")
    op.drop_table("archive_jobs")
