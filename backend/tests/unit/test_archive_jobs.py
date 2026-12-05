"""Event archive as a background job: the route returns 202 with a job, the
cascade runs in its own session and reports progress through separate sessions,
one running job per event, stale jobs become interrupted, and archiving again
resumes."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.archive_job import ArchiveJob, ArchiveJobStatus
from app.models.event import Event
from app.services import archive_job_service as jobs
from app.services.event_archive_service import EventArchiveService
from tests.personal_data_seed import make_event

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def job_sessions(async_engine, monkeypatch):
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(jobs, "session_factory", factory)
    return factory


async def _event(db, **kw):
    kw.setdefault("is_active", False)
    return await make_event(db, "Archive Job Event", **kw)


async def _job(factory, job_id) -> ArchiveJob:
    async with factory() as s:
        return await s.get(ArchiveJob, job_id)


# --------------------------------------------------------------------- cascade

async def test_cascade_reports_every_step_in_order(db_session):
    event = await _event(db_session)
    seen = []

    async def progress(step, state):
        seen.append(step)

    await EventArchiveService(db_session).archive(event.id, progress=progress)
    assert seen == list(EventArchiveService.STEPS)


async def test_dry_run_reports_nothing(db_session):
    event = await _event(db_session)
    seen = []

    async def progress(step, state):
        seen.append(step)

    await EventArchiveService(db_session).archive(event.id, dry_run=True, progress=progress)
    assert seen == []


async def test_a_failing_progress_callback_does_not_stop_the_cascade(db_session):
    event = await _event(db_session)

    async def progress(step, state):
        raise RuntimeError("progress store down")

    await EventArchiveService(db_session).archive(event.id, progress=progress)
    await db_session.refresh(event)
    assert event.is_archived is True


# ---------------------------------------------------------------------- runner

async def test_job_runs_in_background_and_succeeds(db_session, job_sessions):
    event = await _event(db_session)
    job = await jobs.start_archive_job(db_session, event.id, actor_user_id=None)
    assert job.status == "running"
    await jobs.wait_for_running_tasks()

    done = await _job(job_sessions, job.id)
    assert done.status == ArchiveJobStatus.SUCCEEDED.value
    assert done.step == "done" and done.finished_at is not None
    assert done.counts["participant_count"] == 0
    assert done.failures == []
    async with job_sessions() as s:
        assert (await s.get(Event, event.id)).is_archived is True


async def test_progress_is_visible_from_another_session_while_running(db_session, job_sessions):
    event = await _event(db_session)
    reached, release = asyncio.Event(), asyncio.Event()

    async def slow_archive(self, event_id, *, progress=None, **kw):
        await progress("instances", {"instances": {"done": 2, "total": 5}})
        reached.set()
        await release.wait()
        return {"participant_count": 0}

    with patch.object(EventArchiveService, "archive", slow_archive):
        job = await jobs.start_archive_job(db_session, event.id, actor_user_id=None)
        await asyncio.wait_for(reached.wait(), 5)
        mid = await _job(job_sessions, job.id)
        assert (mid.status, mid.step) == ("running", "instances")
        assert mid.progress == {"instances": {"done": 2, "total": 5}}
        release.set()
        await jobs.wait_for_running_tasks()
    assert (await _job(job_sessions, job.id)).status == "succeeded"


async def test_failures_make_the_job_partial(db_session, job_sessions):
    event = await _event(db_session)

    async def archive_with_failure(self, event_id, **kw):
        self.failures.append("Instance 7: provider did not confirm")
        return {"participant_count": 0, "instances_failed": 1}

    with patch.object(EventArchiveService, "archive", archive_with_failure):
        job = await jobs.start_archive_job(db_session, event.id, actor_user_id=None)
        await jobs.wait_for_running_tasks()
    done = await _job(job_sessions, job.id)
    assert done.status == ArchiveJobStatus.PARTIAL.value
    assert done.failures == ["Instance 7: provider did not confirm"]


async def test_an_exception_fails_the_job_with_the_error(db_session, job_sessions):
    event = await _event(db_session)

    async def broken(self, event_id, **kw):
        raise RuntimeError("database went away")

    with patch.object(EventArchiveService, "archive", broken):
        job = await jobs.start_archive_job(db_session, event.id, actor_user_id=None)
        await jobs.wait_for_running_tasks()
    done = await _job(job_sessions, job.id)
    assert done.status == ArchiveJobStatus.FAILED.value
    assert "database went away" in done.error


async def test_only_one_running_job_per_event(db_session):
    event = await _event(db_session)
    release = asyncio.Event()

    async def waiting(self, event_id, **kw):
        await release.wait()
        return {}

    with patch.object(EventArchiveService, "archive", waiting):
        first = await jobs.start_archive_job(db_session, event.id, actor_user_id=None)
        with pytest.raises(jobs.ArchiveInProgressError) as exc:
            await jobs.start_archive_job(db_session, event.id, actor_user_id=None)
        assert exc.value.job.id == first.id
        release.set()
        await jobs.wait_for_running_tasks()


async def test_stale_running_job_reads_as_interrupted_and_can_be_resumed(db_session, job_sessions):
    event = await _event(db_session)
    old = datetime.now(timezone.utc) - jobs.STALE_AFTER - timedelta(minutes=1)
    stale = ArchiveJob(event_id=event.id, status="running", step="instances", progress={}, failures=[],
                       started_at=old, heartbeat_at=old)
    db_session.add(stale)
    await db_session.commit()

    latest = await jobs.get_latest_job(db_session, event.id)
    assert latest.status == ArchiveJobStatus.INTERRUPTED.value

    resumed = await jobs.start_archive_job(db_session, event.id, actor_user_id=None)
    await jobs.wait_for_running_tasks()
    assert resumed.id != stale.id
    assert (await _job(job_sessions, resumed.id)).status == "succeeded"


async def test_startup_marks_running_jobs_interrupted(db_session, job_sessions):
    event = await _event(db_session)
    db_session.add(ArchiveJob(event_id=event.id, status="running", progress={}, failures=[]))
    await db_session.commit()

    assert await jobs.mark_stale_jobs_interrupted() == 1
    async with job_sessions() as s:
        statuses = (await s.execute(select(ArchiveJob.status).where(ArchiveJob.event_id == event.id))).scalars().all()
    assert statuses == ["interrupted"]


# ---------------------------------------------------------------------- routes

async def test_archive_route_returns_202_and_job_then_latest_shows_result(authenticated_admin_client, db_session):
    event = await _event(db_session)
    resp = await authenticated_admin_client.post(f"/api/admin/events/{event.id}/archive")
    assert resp.status_code == 202
    job = resp.json()["job"]
    assert job["status"] == "running" and job["event_id"] == event.id

    await jobs.wait_for_running_tasks()
    latest = (await authenticated_admin_client.get(f"/api/admin/events/{event.id}/archive-jobs/latest")).json()["job"]
    assert latest["id"] == job["id"] and latest["status"] == "succeeded"
    assert latest["counts"]["participant_count"] == 0
    by_id = (await authenticated_admin_client.get(f"/api/admin/archive-jobs/{job['id']}")).json()["job"]
    assert by_id["status"] == "succeeded"


async def test_routes_refuse_while_an_archive_runs(authenticated_admin_client, db_session):
    event = await _event(db_session)
    release = asyncio.Event()

    async def waiting(self, event_id, **kw):
        await release.wait()
        return {}

    with patch.object(EventArchiveService, "archive", waiting):
        assert (await authenticated_admin_client.post(f"/api/admin/events/{event.id}/archive")).status_code == 202
        assert (await authenticated_admin_client.post(f"/api/admin/events/{event.id}/archive")).status_code == 409
        assert (await authenticated_admin_client.post(f"/api/admin/events/{event.id}/activate")).status_code == 409
        assert (await authenticated_admin_client.post(f"/api/admin/events/{event.id}/unarchive")).status_code == 409
        release.set()
        await jobs.wait_for_running_tasks()


async def test_active_event_cannot_be_archived(authenticated_admin_client, db_session):
    event = await _event(db_session, is_active=True)
    resp = await authenticated_admin_client.post(f"/api/admin/events/{event.id}/archive")
    assert resp.status_code == 400


async def test_latest_is_null_before_any_archive(authenticated_admin_client, db_session):
    event = await _event(db_session)
    resp = await authenticated_admin_client.get(f"/api/admin/events/{event.id}/archive-jobs/latest")
    assert resp.status_code == 200 and resp.json() == {"job": None}
