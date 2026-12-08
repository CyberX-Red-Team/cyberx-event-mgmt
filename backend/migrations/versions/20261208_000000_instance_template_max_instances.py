"""Per-template instance cap: instance_templates.max_instances (#35).

NULL or 0 means no template limit, so adding the column changes nothing until
an admin sets a value. The provider caps (app settings) still apply on top.

Revision ID: 20261208_000000
Revises: 20261207_000000
Create Date: 2026-12-08 00:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = "20261208_000000"
down_revision = "20261207_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("instance_templates", sa.Column("max_instances", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("instance_templates", "max_instances")
