"""Discord role label color (#52).

Optional "#rrggbb" shown on the label chip in the portal, usually the
Discord role's own color. NULL means the default chip color.

Revision ID: 20261212_000000
Revises: 20261211_000000
Create Date: 2026-12-12 00:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = "20261212_000000"
down_revision = "20261211_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("discord_roles", sa.Column("color", sa.String(7), nullable=True))


def downgrade() -> None:
    op.drop_column("discord_roles", "color")
