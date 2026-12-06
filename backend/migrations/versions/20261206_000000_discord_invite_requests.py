"""Discord invites are created by Cipherbot: request marker and replaced-code tracking.

The portal no longer calls Discord. Activation (and an admin reset) sets
discord_invite_requested_at; the bot polls /api/bot/invites/pending-creation,
creates the invite and reports it to /api/bot/invites/created.

discord_invite_replaced_code keeps the code an admin reset replaced, so the bot
revokes it (pending-revocation) and a late report of it is refused instead of
stored again. discord_invite_replaced_revoked_at records that the bot revoked it.

Revision ID: 20261206_000000
Revises: 20261205_000000
Create Date: 2026-12-06 00:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = "20261206_000000"
down_revision = "20261205_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("event_participations",
                  sa.Column("discord_invite_requested_at", sa.TIMESTAMP(timezone=True), nullable=True))
    op.add_column("event_participations",
                  sa.Column("discord_invite_replaced_code", sa.String(50), nullable=True))
    op.add_column("event_participations",
                  sa.Column("discord_invite_replaced_revoked_at", sa.TIMESTAMP(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("event_participations", "discord_invite_replaced_revoked_at")
    op.drop_column("event_participations", "discord_invite_replaced_code")
    op.drop_column("event_participations", "discord_invite_requested_at")
