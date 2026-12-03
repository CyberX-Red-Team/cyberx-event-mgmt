"""Email workflows: stop overriding logo_url with the SendGrid-hosted logo.

Workflows passed logo_url = an http:// image on SendGrid's CDN, which breaks once
SendGrid is gone (SES move) and is plain http. The portal now provides logo_url
itself (served over https from /static/img/email/cyberx-logo.png), so the
override is removed where it points at SendGrid. Other values are left alone.

Downgrade can't know the old URL per row and does nothing (the default works).

Revision ID: 20261203_030000
Revises: 20261203_020000
Create Date: 2026-12-03 03:00:00
"""
import json

import sqlalchemy as sa
from alembic import op

revision = "20261203_030000"
down_revision = "20261203_020000"
branch_labels = None
depends_on = None

SENDGRID_IMAGE_HOSTS = ("sendgrid.net", "sendgrid.com")


def upgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(sa.text("SELECT id, custom_vars FROM email_workflows WHERE custom_vars IS NOT NULL")).fetchall()
    for row_id, raw in rows:
        data = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(data, dict):
            continue
        logo = str(data.get("logo_url") or "")
        if logo and any(host in logo for host in SENDGRID_IMAGE_HOSTS):
            data.pop("logo_url")
            conn.execute(
                sa.text("UPDATE email_workflows SET custom_vars = :v WHERE id = :id"),
                {"v": json.dumps(data), "id": row_id},
            )


def downgrade() -> None:
    pass
