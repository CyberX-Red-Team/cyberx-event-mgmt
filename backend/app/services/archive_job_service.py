"""Run the event archive cascade as a background job.

The archive route only validates, inserts an ``archive_jobs`` row and starts
the cascade in an asyncio task inside the portal process; the admin UI polls
the job for progress. That keeps the HTTP request short (an archive with many
instances takes minutes), and the result survives the browser closing.

Sessions: the cascade runs in its own session, and every progress write uses a
short separate session, so progress is visible while the cascade works. Never
the request's session: it is closed once the response is sent.

Interruption: if the portal restarts mid-archive, the task dies with it and the
job's heartbeat stops. Stale running jobs are marked ``interrupted`` (at
startup, and whenever a job is read). Every cascade step is idempotent, so
starting the archive again resumes it.
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.archive_job import ArchiveJob, ArchiveJobStatus
from app.services.event_archive_service import EventArchiveService

logger = logging.getLogger(__name__)

# A running job whose heartbeat is older than this is treated as interrupted.
# Heartbeats are written before every step and after every instance, so even a
# slow provider call leaves plenty of margin.
STALE_AFTER = timedelta(minutes=5)

# Strong references to running tasks (asyncio keeps only weak ones).
_running_tasks: set[asyncio.Task] = set()

# Tests point this at the test database.
session_factory = AsyncSessionLocal


class ArchiveInProgressError(Exception):
    def __init__(self, job: ArchiveJob):
        super().__init__(f"An archive is already running for event {job.event_id} (job {job.id})")
        self.job = job


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _is_stale(job: ArchiveJob, now: Optional[datetime] = None) -> bool:
    if job.status != ArchiveJobStatus.RUNNING.value or job.heartbeat_at is None:
        return False
    beat = job.heartbeat_at if job.heartbeat_at.tzinfo else job.heartbeat_at.replace(tzinfo=timezone.utc)
    return (now or _now()) - beat > STALE_AFTER


async def _mark_interrupted(session: AsyncSession, job: ArchiveJob) -> None:
    job.status = ArchiveJobStatus.INTERRUPTED.value
    job.finished_at = _now()
    await session.commit()
    logger.warning("Archive job %d for event %d marked interrupted (no heartbeat)", job.id, job.event_id)


async def mark_stale_jobs_interrupted() -> int:
    """Portal startup: any job still 'running' belongs to a process that's gone."""
    async with session_factory() as session:
        jobs = (await session.execute(
            select(ArchiveJob).where(ArchiveJob.status == ArchiveJobStatus.RUNNING.value)
        )).scalars().all()
        # At startup no task of ours is running, so every running job is orphaned.
        for job in jobs:
            await _mark_interrupted(session, job)
        return len(jobs)


async def get_job(session: AsyncSession, job_id: int) -> Optional[ArchiveJob]:
    job = await session.get(ArchiveJob, job_id)
    if job and _is_stale(job):
        await _mark_interrupted(session, job)
    return job


async def get_latest_job(session: AsyncSession, event_id: int) -> Optional[ArchiveJob]:
    job = (await session.execute(
        select(ArchiveJob).where(ArchiveJob.event_id == event_id)
        .order_by(ArchiveJob.started_at.desc(), ArchiveJob.id.desc()).limit(1)
    )).scalar_one_or_none()
    if job and _is_stale(job):
        await _mark_interrupted(session, job)
    return job


async def running_job(session: AsyncSession, event_id: int) -> Optional[ArchiveJob]:
    job = await get_latest_job(session, event_id)
    return job if job and job.status == ArchiveJobStatus.RUNNING.value else None


async def start_archive_job(
    session: AsyncSession,
    event_id: int,
    *,
    actor_user_id: Optional[int],
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> ArchiveJob:
    """Insert a running job and start the cascade in the background.

    Raises ArchiveInProgressError if this event already has a running job.
    The caller validates the event (exists, not active).
    """
    existing = await running_job(session, event_id)
    if existing:
        raise ArchiveInProgressError(existing)

    job = ArchiveJob(event_id=event_id, status=ArchiveJobStatus.RUNNING.value, progress={}, failures=[],
                     started_by_user_id=actor_user_id, started_at=_now(), heartbeat_at=_now())
    session.add(job)
    try:
        await session.commit()
    except IntegrityError:  # lost a race with another start (unique running index)
        await session.rollback()
        existing = await running_job(session, event_id)
        if existing:
            raise ArchiveInProgressError(existing)
        raise
    await session.refresh(job)

    task = asyncio.create_task(
        _run(job.id, event_id, actor_user_id, ip_address, user_agent),
        name=f"archive-event-{event_id}-job-{job.id}",
    )
    _running_tasks.add(task)
    task.add_done_callback(_running_tasks.discard)
    logger.info("Archive job %d started for event %d", job.id, event_id)
    return job


async def _write(job_id: int, **values) -> None:
    async with session_factory() as s:
        await s.execute(update(ArchiveJob).where(ArchiveJob.id == job_id).values(heartbeat_at=_now(), **values))
        await s.commit()


async def _run(job_id: int, event_id: int, actor_user_id, ip_address, user_agent) -> None:
    async def progress(step: str, state: dict) -> None:
        await _write(job_id, step=step, progress=state)

    try:
        async with session_factory() as session:
            cascade = EventArchiveService(session)
            counts = await cascade.archive(
                event_id, actor_user_id=actor_user_id, ip_address=ip_address,
                user_agent=user_agent, progress=progress,
            )
            failures = list(cascade.failures)
        status = ArchiveJobStatus.PARTIAL if failures else ArchiveJobStatus.SUCCEEDED
        await _write(job_id, status=status.value, step="done", counts=counts, failures=failures, finished_at=_now())
        logger.info("Archive job %d for event %d finished: %s (%d failures)", job_id, event_id, status.value, len(failures))
    except Exception as e:
        logger.exception("Archive job %d for event %d failed", job_id, event_id)
        try:
            await _write(job_id, status=ArchiveJobStatus.FAILED.value, error=str(e)[:2000], finished_at=_now())
        except Exception:
            logger.exception("Could not record failure of archive job %d", job_id)


async def wait_for_running_tasks() -> None:
    """Tests: let started archive tasks finish."""
    while _running_tasks:
        await asyncio.gather(*list(_running_tasks), return_exceptions=True)


async def event_is_archiving(session: AsyncSession, event_id: int) -> bool:
    return await running_job(session, event_id) is not None


__all__ = [
    "ArchiveInProgressError", "STALE_AFTER", "start_archive_job", "get_job", "get_latest_job",
    "running_job", "event_is_archiving", "mark_stale_jobs_interrupted", "wait_for_running_tasks",
]
