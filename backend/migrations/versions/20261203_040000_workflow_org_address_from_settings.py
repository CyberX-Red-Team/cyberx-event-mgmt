"""Email workflows: take the sender's postal address from settings.ORG_ADDRESS.

Every workflow that set org_address in custom_vars carried the same old,
informally formatted address, which overrides the portal default. The address
now comes from the ORG_ADDRESS setting (standard postal format, for CAN-SPAM /
CASL; a secret, so it stays out of this public repo), so org_address is removed
from the workflows and they fall back to the setting. A workflow can still set
its own org_address afterwards.

Downgrade does nothing: the setting provides the value either way.

Revision ID: 20261203_040000
Revises: 20261203_030000
Create Date: 2026-12-03 04:00:00
"""
import json

import sqlalchemy as sa
from alembic import op

revision = "20261203_040000"
down_revision = "20261203_030000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(sa.text("SELECT id, custom_vars FROM email_workflows WHERE custom_vars IS NOT NULL")).fetchall()
    for row_id, raw in rows:
        data = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(data, dict) and "org_address" in data:
            data.pop("org_address")
            conn.execute(
                sa.text("UPDATE email_workflows SET custom_vars = :v WHERE id = :id"),
                {"v": json.dumps(data), "id": row_id},
            )


def downgrade() -> None:
    pass
