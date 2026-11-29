"""Unique index on email_events.sendgrid_event_id.

SendGrid retries a webhook delivery that did not get a 2xx, and the old
handler stored every event it was given, so the same sg_event_id can already
appear more than once. This migration:

1. Deletes duplicate rows, keeping the lowest id for each sendgrid_event_id
   (the first copy received; later copies are identical retries).
2. Creates a plain (non-partial) unique index. NULL sendgrid_event_id values
   (emails we log ourselves, e.g. event_type="sent") remain allowed and
   distinct. A non-partial index is required for
   ``ON CONFLICT (sendgrid_event_id) DO NOTHING`` to infer it.

The table is small (the whole database is ~30 MB), so a regular CREATE INDEX
is used rather than CONCURRENTLY; it takes a brief write lock on email_events.

Revision ID: 20261128_000000
Revises: 20261127_000000
Create Date: 2026-11-28 00:00:00
"""
from alembic import op

revision = "20261128_000000"
down_revision = "20261127_000000"
branch_labels = None
depends_on = None

INDEX_NAME = "uq_email_events_sendgrid_event_id"


def upgrade():
    op.execute(
        """
        DELETE FROM email_events
        WHERE sendgrid_event_id IS NOT NULL
          AND id NOT IN (
              SELECT MIN(id) FROM email_events
              WHERE sendgrid_event_id IS NOT NULL
              GROUP BY sendgrid_event_id
          )
        """
    )
    op.create_index(INDEX_NAME, "email_events", ["sendgrid_event_id"], unique=True)


def downgrade():
    # Deleted duplicates are not restored (they were identical retries).
    op.drop_index(INDEX_NAME, table_name="email_events")
