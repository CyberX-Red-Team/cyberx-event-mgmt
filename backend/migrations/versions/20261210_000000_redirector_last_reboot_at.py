"""Redirector reboot cooldown: redirectors.last_reboot_at (#36).

Set when a reboot is requested through the portal; a second reboot of the same
redirector within the cooldown is refused. NULL means never rebooted from the
portal, so adding the column changes nothing.

Revision ID: 20261210_000000
Revises: 20261209_000000
Create Date: 2026-12-10 00:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = "20261210_000000"
down_revision = "20261209_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("redirectors", sa.Column("last_reboot_at", sa.TIMESTAMP(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("redirectors", "last_reboot_at")
