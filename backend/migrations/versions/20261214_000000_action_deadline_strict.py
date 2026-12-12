"""Strict or lenient action deadlines (#137).

A strict batch stops accepting answers once its deadline passes: pending
actions are marked expired. Lenient (the default, and every existing row)
keeps today's behavior of accepting late answers.

Revision ID: 20261214_000000
Revises: 20261213_000000
Create Date: 2026-12-14 00:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = "20261214_000000"
down_revision = "20261213_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "participant_actions",
        sa.Column("deadline_strict", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("participant_actions", "deadline_strict")
