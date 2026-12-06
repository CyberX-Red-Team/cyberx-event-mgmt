"""Run bulk CPE certificate issue / PDF regeneration as a background job.

A bulk run takes about 1.7 s per certificate (Gotenberg conversion + signature
overlay + R2 upload), and the edge → portal Worker → container chain drops a
request after about 90 s: the admin got a 503 while the run carried on unseen
(plans/CPE_BULK_LOAD_TEST.md). So the routes only validate, insert a
``cpe_jobs`` row and start the work in an asyncio task; the admin UI polls the
job for progress.

Same shape as archive_job_service:
- Sessions: the run uses its own session, and every progress write a short
  separate one, so progress is visible while the run works. Never the
  request's session: it is closed once the response is sent.
- Interruption: if the portal restarts mid-run, the task dies with it and the
  heartbeat stops. Stale running jobs are marked ``interrupted`` (at startup,
  and whenever a job is read). Certificates are committed one at a time, so
  starting the run again skips everyone already done.
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.cpe_job import MAX_FAILURES, CPEJob, CPEJobKind, CPEJobStatus
from app.services.audit_service import AuditService
from app.services.cpe_certificate_service import CPECertificateService

logger = logging.getLogger(__name__)

# A running job whose heartbeat is older than this is treated as interrupted.
# Heartbeats are written after every certificate; the slowest step is waiting
# for Gotenberg to start (up to 180 s), which is written before and after.
STALE_AFTER = timedelta(minutes=5)

# Strong references to running tasks (asyncio keeps only weak ones).
_running_tasks: set[asyncio.Task] = set()

# Tests point this at the test database.
session_factory = AsyncSessionLocal


class CPEJobInProgressError(Exception):
    def __init__(self, job: CPEJob):
        super().__init__(f"A CPE job is already running for event {job.event_id} (job {job.id})")
        self.job = job


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _is_stale(job: CPEJob, now: Optional[datetime] = None) -> bool:
    if job.status != CPEJobStatus.RUNNING.value or job.heartbeat_at is None:
        return False
    beat = job.heartbeat_at if job.heartbeat_at.tzinfo else job.heartbeat_at.replace(tzinfo=timezone.utc)
    return (now or _now()) - beat > STALE_AFTER


async def _mark_interrupted(session: AsyncSession, job: CPEJob) -> None:
    job.status = CPEJobStatus.INTERRUPTED.value
    job.finished_at = _now()
    await session.commit()
    logger.warning("CPE job %d for event %d marked interrupted (no heartbeat)", job.id, job.event_id)


async def mark_stale_jobs_interrupted() -> int:
    """Portal startup: any job still 'running' belongs to a process that's gone."""
    async with session_factory() as session:
        jobs = (await session.execute(
            select(CPEJob).where(CPEJob.status == CPEJobStatus.RUNNING.value)
        )).scalars().all()
        for job in jobs:
            await _mark_interrupted(session, job)
        return len(jobs)


async def get_job(session: AsyncSession, job_id: int) -> Optional[CPEJob]:
    job = await session.get(CPEJob, job_id)
    if job and _is_stale(job):
        await _mark_interrupted(session, job)
    return job


async def get_latest_job(session: AsyncSession, event_id: int) -> Optional[CPEJob]:
    job = (await session.execute(
        select(CPEJob).where(CPEJob.event_id == event_id)
        .order_by(CPEJob.started_at.desc(), CPEJob.id.desc()).limit(1)
    )).scalar_one_or_none()
    if job and _is_stale(job):
        await _mark_interrupted(session, job)
    return job


async def running_job(session: AsyncSession, event_id: int) -> Optional[CPEJob]:
    job = await get_latest_job(session, event_id)
    return job if job and job.status == CPEJobStatus.RUNNING.value else None


async def _insert_job(session: AsyncSession, event_id: int, kind: CPEJobKind, total: int,
                      actor_user_id: Optional[int]) -> CPEJob:
    existing = await running_job(session, event_id)
    if existing:
        raise CPEJobInProgressError(existing)
    job = CPEJob(event_id=event_id, kind=kind.value, status=CPEJobStatus.RUNNING.value, total=total, done=0,
                 counts={}, failures=[], started_by_user_id=actor_user_id, started_at=_now(), heartbeat_at=_now())
    session.add(job)
    try:
        await session.commit()
    except IntegrityError:  # lost a race with another start (unique running index)
        await session.rollback()
        existing = await running_job(session, event_id)
        if existing:
            raise CPEJobInProgressError(existing)
        raise
    await session.refresh(job)
    return job


def _spawn(coro, name: str) -> None:
    task = asyncio.create_task(coro, name=name)
    _running_tasks.add(task)
    task.add_done_callback(_running_tasks.discard)


async def start_issue_job(
    session: AsyncSession,
    event_id: int,
    user_ids: list[int],
    *,
    actor_user_id: Optional[int],
    skip_eligibility: bool = False,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
) -> CPEJob:
    """Insert a running issue job and start it in the background.

    Raises CPEJobInProgressError if this event already has a running CPE job.
    The caller validates the event (exists, not archived).
    """
    user_ids = list(dict.fromkeys(user_ids))  # drop repeats, keep order
    job = await _insert_job(session, event_id, CPEJobKind.ISSUE, len(user_ids), actor_user_id)
    _spawn(_run_issue(job.id, event_id, user_ids, actor_user_id, skip_eligibility, ip_address, user_agent),
           name=f"cpe-issue-event-{event_id}-job-{job.id}")
    logger.info("CPE issue job %d started for event %d (%d users)", job.id, event_id, len(user_ids))
    return job


async def start_regenerate_job(
    session: AsyncSession,
    event_id: int,
    certificate_ids: Optional[list[int]] = None,
    *,
    actor_user_id: Optional[int],
) -> CPEJob:
    """Insert a running regenerate job and start it in the background.

    ``total`` is filled in once the run has looked up which certificates need a PDF.
    """
    job = await _insert_job(session, event_id, CPEJobKind.REGENERATE, 0, actor_user_id)
    _spawn(_run_regenerate(job.id, event_id, certificate_ids),
           name=f"cpe-regenerate-event-{event_id}-job-{job.id}")
    logger.info("CPE regenerate job %d started for event %d", job.id, event_id)
    return job


async def _write(job_id: int, **values) -> None:
    async with session_factory() as s:
        await s.execute(update(CPEJob).where(CPEJob.id == job_id).values(heartbeat_at=_now(), **values))
        await s.commit()


def _progress_writer(job_id: int):
    async def progress(done: int, total: int, counts: dict, failures: list) -> None:
        await _write(job_id, done=done, total=total, counts=dict(counts), failures=list(failures[:MAX_FAILURES]))
    return progress


async def _finish(job_id: int, result: dict) -> CPEJobStatus:
    failures = result["failed"]
    status = CPEJobStatus.PARTIAL if failures else CPEJobStatus.SUCCEEDED
    await _write(job_id, status=status.value, counts=result["counts"],
                 failures=list(failures[:MAX_FAILURES]), finished_at=_now())
    return status


async def _fail(job_id: int, kind: str, e: Exception) -> None:
    logger.exception("CPE %s job %d failed", kind, job_id)
    try:
        await _write(job_id, status=CPEJobStatus.FAILED.value, error=str(e)[:2000], finished_at=_now())
    except Exception:
        logger.exception("Could not record failure of CPE job %d", job_id)


async def _start_gotenberg():
    """Start Gotenberg if this deployment manages it; returns (manager, ready)."""
    from app.services.sidecar_manager import get_sidecar_manager

    manager = get_sidecar_manager()
    if not manager.enabled:
        return manager, True
    return manager, await manager.start_gotenberg()


async def _stop_gotenberg(manager) -> None:
    if manager.enabled:
        try:
            await manager.stop_gotenberg()
        except Exception:
            logger.exception("Could not stop Gotenberg after a CPE job")


async def _run_issue(job_id, event_id, user_ids, actor_user_id, skip_eligibility, ip_address, user_agent) -> None:
    manager = None
    try:
        manager, ready = await _start_gotenberg()
        if not ready:
            # As before: certificates are still issued, without PDFs (regenerate them later).
            logger.warning("Gotenberg not ready - CPE job %d issues certificates without PDFs", job_id)
        await _write(job_id)  # heartbeat after the (possibly long) Gotenberg start
        async with session_factory() as session:
            result = await CPECertificateService(session).bulk_issue(
                event_id=event_id, user_ids=user_ids, issued_by_user_id=actor_user_id,
                skip_eligibility=skip_eligibility, progress=_progress_writer(job_id),
            )
            if result["issued"]:
                await AuditService(session).log_bulk_certificate_issue(
                    user_id=actor_user_id, event_id=event_id, count=len(result["issued"]),
                    ip_address=ip_address, user_agent=user_agent,
                )
        status = await _finish(job_id, result)
        logger.info("CPE issue job %d for event %d finished: %s %s", job_id, event_id, status.value, result["counts"])
    except Exception as e:
        await _fail(job_id, "issue", e)
    finally:
        if manager is not None:
            await _stop_gotenberg(manager)


async def _run_regenerate(job_id, event_id, certificate_ids) -> None:
    manager = None
    try:
        manager, ready = await _start_gotenberg()
        if not ready:
            raise RuntimeError("Gotenberg did not become ready in time")
        await _write(job_id)
        async with session_factory() as session:
            result = await CPECertificateService(session).bulk_regenerate_pdfs(
                event_id=event_id, certificate_ids=certificate_ids, progress=_progress_writer(job_id),
            )
        status = await _finish(job_id, result)
        logger.info("CPE regenerate job %d for event %d finished: %s %s",
                    job_id, event_id, status.value, result["counts"])
    except Exception as e:
        await _fail(job_id, "regenerate", e)
    finally:
        if manager is not None:
            await _stop_gotenberg(manager)


async def wait_for_running_tasks() -> None:
    """Tests: let started CPE tasks finish."""
    while _running_tasks:
        await asyncio.gather(*list(_running_tasks), return_exceptions=True)


__all__ = [
    "CPEJobInProgressError", "STALE_AFTER", "start_issue_job", "start_regenerate_job", "get_job",
    "get_latest_job", "running_job", "mark_stale_jobs_interrupted", "wait_for_running_tasks",
]
