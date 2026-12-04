"""Batch ingest of SendGrid event webhooks.

One webhook delivery (a JSON array of events) is processed in ONE transaction:

1. Parse and drop malformed events (no ``email`` or ``event``).
2. Look up the affected users by ``email_normalized`` (locking their rows on
   PostgreSQL so two concurrent batches cannot interleave status updates).
3. Bulk-insert every event into ``email_events`` with
   ``ON CONFLICT (sendgrid_event_id) DO NOTHING``; ``RETURNING`` tells us
   which rows are new. SendGrid retries a delivery that did not get a 2xx,
   so duplicates are expected and must be harmless.
4. Apply ``users.email_status`` changes for the NEW events only, in arrival
   order, using the timestamp ordering the per-event handler always used:
   an event changes the status only if its timestamp is >= the user's
   ``email_status_timestamp``.
5. Commit. Any exception rolls the whole batch back and propagates, so the
   HTTP handler returns 5xx and SendGrid (or the Cloudflare queue) retries.

The same algorithm is implemented in TypeScript for the Cloudflare queue
consumer (cloudflare/packages/shared/src/sendgrid.ts). Shared test vectors in
cloudflare/packages/shared/test-vectors/ keep the two in step.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.utils.validation import normalize_email
from app.models.audit_log import EmailEvent
from app.models.user import User

logger = logging.getLogger(__name__)

# Engagement events are never stored: the Privacy Policy says we don't track
# whether people open our emails or click links in them. If open or click
# tracking is ever switched on in SendGrid, these events are counted as
# "ignored" and dropped.
IGNORED_EVENT_TYPES: frozenset[str] = frozenset({"open", "click"})

# SendGrid event type -> users.email_status. Events not listed (processed,
# deferred) are recorded but do not change the status.
EMAIL_STATUS_MAP: dict[str, str] = {
    "bounce": "BOUNCED",
    "dropped": "BOUNCED",
    "spamreport": "SPAM_REPORTED",
    "unsubscribe": "UNSUBSCRIBED",
    "group_unsubscribe": "UNSUBSCRIBED",
    "delivered": "GOOD",
    "group_resubscribe": "GOOD",
}

# Rows per INSERT statement (6 bind params each; well under PG's 32767 limit).
INSERT_CHUNK = 1000


@dataclass(frozen=True)
class ParsedEvent:
    email: str
    email_normalized: str
    event_type: str
    sg_event_id: str | None
    sg_message_id: str | None
    timestamp: int | None
    payload: dict[str, Any]
    template_name: str | None = None  # the portal's "template" custom arg


@dataclass
class UserState:
    user_id: int
    status: str | None
    status_ts: int  # 0 when never set


@dataclass
class IngestResult:
    received: int = 0
    skipped: int = 0
    ignored: int = 0
    inserted: int = 0
    duplicates: int = 0
    status_changes: list[tuple[int, str, str]] = field(default_factory=list)  # (user_id, old, new)

    def as_dict(self) -> dict[str, int]:
        return {
            "received": self.received,
            "skipped": self.skipped,
            "ignored": self.ignored,
            "inserted": self.inserted,
            "duplicates": self.duplicates,
            "status_changes": len(self.status_changes),
        }


def _as_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def parse_events(raw_events: Iterable[Any]) -> tuple[list[ParsedEvent], int, int]:
    """Return (valid events in arrival order, number skipped as malformed,
    number ignored as engagement events: see IGNORED_EVENT_TYPES)."""
    parsed: list[ParsedEvent] = []
    skipped = 0
    ignored = 0
    for raw in raw_events:
        if not isinstance(raw, dict):
            skipped += 1
            continue
        email = raw.get("email")
        event_type = raw.get("event")
        if not email or not event_type or not isinstance(email, str) or not isinstance(event_type, str):
            skipped += 1
            continue
        if event_type in IGNORED_EVENT_TYPES:
            ignored += 1
            continue
        sg_event_id = raw.get("sg_event_id")
        parsed.append(
            ParsedEvent(
                email=email[:255],
                email_normalized=normalize_email(email),
                event_type=event_type[:50],
                sg_event_id=str(sg_event_id)[:255] if sg_event_id else None,
                sg_message_id=(str(raw["sg_message_id"])[:255] if raw.get("sg_message_id") else None),
                timestamp=_as_int(raw.get("timestamp")),
                payload=raw,
                template_name=(str(raw["template"])[:100] if raw.get("template") else None),
            )
        )
    return parsed, skipped, ignored


def plan_status_updates(
    events: list[ParsedEvent],
    is_new: list[bool],
    users: dict[str, UserState],
    now_ts: int,
) -> dict[int, UserState]:
    """Replay NEW events in arrival order against each user's current state.

    Mirrors the old per-event handler exactly: ``event_ts = timestamp or now``
    and the change applies when ``event_ts >= current_ts``. Returns the final
    state for every user whose status or timestamp changed.
    """
    touched: dict[int, UserState] = {}
    for event, new in zip(events, is_new):
        if not new:
            continue
        state = users.get(event.email_normalized)
        if state is None:
            continue
        new_status = EMAIL_STATUS_MAP.get(event.event_type)
        if not new_status:
            continue
        event_ts = event.timestamp or now_ts
        if event_ts >= state.status_ts:
            state.status = new_status
            state.status_ts = event_ts
            touched[state.user_id] = state
    return touched


def _insert_stmt(dialect_name: str):
    if dialect_name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif dialect_name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:  # pragma: no cover - only PG (prod) and SQLite (tests) are used
        raise RuntimeError(f"Unsupported dialect for webhook ingest: {dialect_name}")
    return insert(EmailEvent.__table__)


def _mark_new(events: list[ParsedEvent], inserted_ids: set[str]) -> list[bool]:
    """True for each event that was inserted by this batch.

    Events without an sg_event_id never conflict, so they are always new.
    Within one batch only the first occurrence of an id counts.
    """
    seen: set[str] = set()
    flags: list[bool] = []
    for event in events:
        if event.sg_event_id is None:
            flags.append(True)
        elif event.sg_event_id in inserted_ids and event.sg_event_id not in seen:
            seen.add(event.sg_event_id)
            flags.append(True)
        else:
            flags.append(False)
    return flags


async def ingest_sendgrid_events(
    session: AsyncSession,
    raw_events: list[Any],
    now_ts: int | None = None,
) -> IngestResult:
    """Ingest one webhook delivery in a single transaction. Raises on failure."""
    result = IngestResult(received=len(raw_events))
    events, result.skipped, result.ignored = parse_events(raw_events)
    if not events:
        return result

    if now_ts is None:
        now_ts = int(datetime.now(timezone.utc).timestamp())

    dialect = session.get_bind().dialect.name
    try:
        # 1. Users touched by this batch (row-locked on PostgreSQL).
        normalized = sorted({e.email_normalized for e in events})
        user_rows = await session.execute(
            select(User.id, User.email_normalized, User.email_status, User.email_status_timestamp)
            .where(User.email_normalized.in_(normalized))
            .order_by(User.id)
            .with_for_update()
        )
        users = {
            row.email_normalized: UserState(row.id, row.email_status, row.email_status_timestamp or 0)
            for row in user_rows
        }
        before = {s.user_id: s.status for s in users.values()}

        # 2. Bulk insert, skipping events already recorded.
        inserted_ids: set[str] = set()
        for start in range(0, len(events), INSERT_CHUNK):
            chunk = events[start:start + INSERT_CHUNK]
            rows = [
                {
                    "user_id": users[e.email_normalized].user_id if e.email_normalized in users else None,
                    "email_to": e.email,
                    "event_type": e.event_type,
                    "sendgrid_event_id": e.sg_event_id,
                    "sendgrid_message_id": e.sg_message_id,
                    "payload": e.payload,
                    "template_name": e.template_name,
                    "processed": False,
                }
                for e in chunk
            ]
            stmt = (
                _insert_stmt(dialect)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["sendgrid_event_id"])
                .returning(EmailEvent.__table__.c.id, EmailEvent.__table__.c.sendgrid_event_id)
            )
            returned = (await session.execute(stmt)).all()
            result.inserted += len(returned)
            inserted_ids.update(r.sendgrid_event_id for r in returned if r.sendgrid_event_id)

        result.duplicates = len(events) - result.inserted

        # 3. Status changes, replaying new events in arrival order.
        is_new = _mark_new(events, inserted_ids)
        for state in plan_status_updates(events, is_new, users, now_ts).values():
            await session.execute(
                update(User)
                .where(User.id == state.user_id)
                .values(email_status=state.status, email_status_timestamp=state.status_ts)
                .execution_options(synchronize_session=False)
            )
            if before.get(state.user_id) != state.status:
                result.status_changes.append((state.user_id, before.get(state.user_id), state.status))

        await session.commit()
    except Exception:
        await session.rollback()
        raise

    for user_id, old, new in result.status_changes:
        log = logger.info if new == "GOOD" else logger.warning
        log("Email status for user %s changed %s -> %s", user_id, old, new)
    return result
