"""Delete stored email open/click events.

The Privacy Policy says we don't track whether people open our emails or click
links in them. Ingest now drops ``open`` and ``click`` events
(app.services.email_event_ingest.IGNORED_EVENT_TYPES); this removes the ones
stored before that change (production had one of each, from before SendGrid
open tracking was turned off).

Data-only and irreversible: downgrade does nothing (the rows can't, and
shouldn't, come back).

Revision ID: 20261203_000000
Revises: 20261128_000000
Create Date: 2026-12-03 00:00:00
"""
from alembic import op

revision = "20261203_000000"
down_revision = "20261128_000000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DELETE FROM email_events WHERE event_type IN ('open', 'click')")


def downgrade() -> None:
    pass
