"""Record when a linked user leaves the Discord server (#175).

The bot reports leaves (left, kicked, pruned, banned) and rejoins. While
discord_left_at is set, the participant portal offers a Rejoin button
instead of "Discord Linked".

Revision ID: 20261215_000000
Revises: 20261214_000000
Create Date: 2026-12-15 00:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = "20261215_000000"
down_revision = "20261214_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("discord_left_at", sa.TIMESTAMP(timezone=True), nullable=True))
    op.add_column("users", sa.Column("discord_left_reason", sa.String(20), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "discord_left_reason")
    op.drop_column("users", "discord_left_at")
