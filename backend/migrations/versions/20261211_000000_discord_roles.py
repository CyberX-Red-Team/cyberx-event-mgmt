"""Platform-managed Discord roles (#52).

discord_roles: Discord server roles whose membership the platform owns
(separate from platform permission roles). discord_role_assignments: hand
assignments, per event for event-scoped roles. New tables only.

Revision ID: 20261211_000000
Revises: 20261210_000000
Create Date: 2026-12-11 00:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = "20261211_000000"
down_revision = "20261210_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "discord_roles",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("discord_role_id", sa.String(32), nullable=False),
        sa.Column("description", sa.String(500), nullable=True),
        sa.Column("scope", sa.String(20), nullable=False, server_default="event"),
        sa.Column("rule", sa.JSON(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("discord_role_id", name="uq_discord_roles_discord_role_id"),
    )
    op.create_index("ix_discord_roles_id", "discord_roles", ["id"])
    op.create_table(
        "discord_role_assignments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("discord_role_id", sa.Integer(),
                  sa.ForeignKey("discord_roles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("event_id", sa.Integer(), sa.ForeignKey("events.id", ondelete="CASCADE"), nullable=True),
        sa.Column("assigned_by_user_id", sa.Integer(),
                  sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("discord_role_id", "user_id", "event_id", name="uq_discord_role_assignment"),
    )
    op.create_index("ix_discord_role_assignments_id", "discord_role_assignments", ["id"])
    op.create_index("ix_discord_role_assignments_discord_role_id", "discord_role_assignments", ["discord_role_id"])
    op.create_index("ix_discord_role_assignments_user_id", "discord_role_assignments", ["user_id"])
    op.create_index("ix_discord_role_assignments_event_id", "discord_role_assignments", ["event_id"])
    # NULLs are distinct in the unique constraint above; persistent assignments need this.
    op.create_index(
        "uq_discord_role_assignment_persistent", "discord_role_assignments", ["discord_role_id", "user_id"],
        unique=True, postgresql_where=sa.text("event_id IS NULL"), sqlite_where=sa.text("event_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_table("discord_role_assignments")
    op.drop_table("discord_roles")
