"""Survey opt-out on users.

Post-event surveys rely on legitimate interest, and the Privacy Policy lets
anyone opt out at any time (profile setting, or the link in every survey email).
Existing users default to not opted out (false).

Revision ID: 20261203_010000
Revises: 20261203_000000
Create Date: 2026-12-03 01:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = "20261203_010000"
down_revision = "20261203_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("survey_opt_out", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("users", sa.Column("survey_opt_out_at", sa.TIMESTAMP(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "survey_opt_out_at")
    op.drop_column("users", "survey_opt_out")
