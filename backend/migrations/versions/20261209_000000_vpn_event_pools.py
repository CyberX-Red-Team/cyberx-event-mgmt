"""Event-scoped VPN pools: vpn_credentials.event_id, vpn_import_jobs.event_id (#46).

Every imported credential now belongs to one event and assignment only draws
from that event's pool. Existing rows stay NULL ("unscoped"): they are never
assigned and an admin attributes or deletes them on the VPN page. The one
reliable backfill is done here: a row linked to an instance gets that
instance's event.

Both foreign keys are ON DELETE SET NULL, not CASCADE: a database cascade
would delete rows without deleting their R2 config files.

Downgrade drops the index, foreign keys and columns; the only data lost is
the new event_id values.

Revision ID: 20261209_000000
Revises: 20261208_000000
Create Date: 2026-12-09 00:00:00
"""
import sqlalchemy as sa
from alembic import op

revision = "20261209_000000"
down_revision = "20261208_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("vpn_credentials", sa.Column("event_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_vpn_credentials_event_id",
        "vpn_credentials",
        "events",
        ["event_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "idx_vpn_event_pool",
        "vpn_credentials",
        ["event_id", "assignment_type", "is_available"],
    )

    op.add_column("vpn_import_jobs", sa.Column("event_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "fk_vpn_import_jobs_event_id",
        "vpn_import_jobs",
        "events",
        ["event_id"],
        ["id"],
        ondelete="SET NULL",
    )

    # Backfill: rows on an instance take the instance's event. Portable
    # correlated form (no UPDATE ... FROM). Rows whose instance has no event
    # stay NULL.
    op.execute(
        "UPDATE vpn_credentials SET event_id = ("
        "SELECT i.event_id FROM instances i "
        "WHERE i.id = vpn_credentials.assigned_to_instance_id"
        ") WHERE event_id IS NULL AND assigned_to_instance_id IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_constraint("fk_vpn_import_jobs_event_id", "vpn_import_jobs", type_="foreignkey")
    op.drop_column("vpn_import_jobs", "event_id")

    op.drop_index("idx_vpn_event_pool", table_name="vpn_credentials")
    op.drop_constraint("fk_vpn_credentials_event_id", "vpn_credentials", type_="foreignkey")
    op.drop_column("vpn_credentials", "event_id")
