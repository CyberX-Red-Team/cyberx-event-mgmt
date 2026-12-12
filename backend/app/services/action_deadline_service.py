"""Strict action deadlines (#137).

A batch's deadline is strict or lenient. Lenient (the default) accepts late
answers. Strict closes the action at the deadline: a pending action past it
is marked expired, either when the participant tries to answer or when the
actions are next read (participant list, badge count, admin list and
statistics), so counts stay right without a cron job.

Expiring never touches confirmed_in_person, the same rule as the archive path.
"""
from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.event import Event
from app.models.participant_action import ActionStatus, ParticipantAction


def _utc(dt: datetime) -> datetime:
    """SQLite hands back naive datetimes; stored deadlines are UTC."""
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_past_strict_deadline(action: ParticipantAction, now: datetime | None = None) -> bool:
    if not action.deadline_strict or action.deadline is None:
        return False
    return _utc(action.deadline) <= (now or datetime.now(timezone.utc))


async def expire_overdue(
    db: AsyncSession, *, user_id: int | None = None, batch_id: str | None = None
) -> int:
    """Mark pending strict actions past their deadline expired. Commits if any changed."""
    stmt = (
        update(ParticipantAction)
        .where(
            ParticipantAction.status == ActionStatus.PENDING.value,
            ParticipantAction.deadline_strict.is_(True),
            ParticipantAction.deadline.is_not(None),
            ParticipantAction.deadline <= datetime.now(timezone.utc),
        )
        .values(status=ActionStatus.EXPIRED.value, updated_at=datetime.now(timezone.utc))
        .execution_options(synchronize_session=False)
    )
    if user_id is not None:
        stmt = stmt.where(ParticipantAction.user_id == user_id)
    if batch_id is not None:
        stmt = stmt.where(ParticipantAction.batch_id == batch_id)
    result = await db.execute(stmt)
    if result.rowcount:
        await db.commit()
    return result.rowcount or 0


async def reopen_deadline_expired(db: AsyncSession, batch_id: str) -> int:
    """When a batch turns lenient, reopen rows its strict deadline expired.

    Rows on archived events were expired by the archive and stay expired.
    Does not commit.
    """
    archived = select(Event.id).where(Event.is_archived.is_(True))
    result = await db.execute(
        update(ParticipantAction)
        .where(
            ParticipantAction.batch_id == batch_id,
            ParticipantAction.status == ActionStatus.EXPIRED.value,
            ParticipantAction.event_id.not_in(archived),
        )
        .values(status=ActionStatus.PENDING.value, updated_at=datetime.now(timezone.utc))
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0
