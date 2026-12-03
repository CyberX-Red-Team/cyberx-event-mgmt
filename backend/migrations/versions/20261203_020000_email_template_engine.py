"""Email templates: rendering engine and sync source.

engine: "format" ({name} placeholders, existing templates, unchanged) or "jinja"
(sandboxed Jinja, synced from the event-email-templates repo by CI).
source_commit / synced_at record the repo commit a synced template came from.

Revision ID: 20261203_020000
Revises: 20261203_010000
Create Date: 2026-12-03 02:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = "20261203_020000"
down_revision = "20261203_010000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("email_templates", sa.Column("engine", sa.String(20), nullable=False, server_default="format"))
    op.add_column("email_templates", sa.Column("source_commit", sa.String(64), nullable=True))
    op.add_column("email_templates", sa.Column("synced_at", sa.TIMESTAMP(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("email_templates", "synced_at")
    op.drop_column("email_templates", "source_commit")
    op.drop_column("email_templates", "engine")
