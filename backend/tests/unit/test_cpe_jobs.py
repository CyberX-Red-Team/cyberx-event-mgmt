"""Bulk CPE issue / regenerate as background jobs: the routes return 202 with a
job, certificates are committed one at a time (a failure costs only that
person), progress is visible from another session, one running job per event,
stale jobs become interrupted, and running again resumes."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.cpe_certificate import CPECertificate
from app.models.cpe_job import CPEJob, CPEJobStatus
from app.services import cpe_job_service as jobs
from app.services.cpe_certificate_service import CPECertificateService
from tests.personal_data_seed import make_event, make_user

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def job_sessions(async_engine, monkeypatch):
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(jobs, "session_factory", factory)
    return factory


@pytest.fixture(autouse=True)
def fake_pdf(monkeypatch):
    """No Gotenberg/R2 in tests: every PDF 'uploads' to a predictable key."""
    async def generate(self, certificate, user, event):
        return f"certificates/{event.slug}/{certificate.certificate_number}.pdf"
    monkeypatch.setattr(CPECertificateService, "_generate_and_upload_pdf", generate)

    async def gotenberg_ready():
        class Manager:
            enabled = False
        return Manager(), True
    monkeypatch.setattr(jobs, "_start_gotenberg", gotenberg_ready)


async def _setup(db, n=3, name="CPE Job Event", **event_kw):
    event_kw.setdefault("start_date", datetime(2029, 3, 1).date())
    event_kw.setdefault("end_date", datetime(2029, 3, 3).date())
    event = await make_event(db, name, year=2029, **event_kw)
    users = [await make_user(db, f"cpejob{i}.{event.id}@example.org", "Cpe", f"Person {i}") for i in range(n)]
    return event, [u.id for u in users]


async def _job(factory, job_id) -> CPEJob:
    async with factory() as s:
        return await s.get(CPEJob, job_id)


async def _certs(factory, event_id) -> list[CPECertificate]:
    async with factory() as s:
        return (await s.execute(select(CPECertificate).where(CPECertificate.event_id == event_id))).scalars().all()


# -------------------------------------------------------------- bulk service

async def test_each_certificate_is_committed_and_a_failure_costs_only_that_person(db_session, job_sessions):
    event, ids = await _setup(db_session)
    real_issue = CPECertificateService.issue_certificate

    async def issue(self, user_id, *a, **kw):
        if user_id == ids[1]:
            raise RuntimeError("R2 down for this one")
        return await real_issue(self, user_id, *a, **kw)

    with patch.object(CPECertificateService, "issue_certificate", issue):
        result = await CPECertificateService(db_session).bulk_issue(
            event_id=event.id, user_ids=ids, issued_by_user_id=None, skip_eligibility=True,
        )
    assert result["counts"] == {"issued": 2, "issued_without_pdf": 0, "skipped_existing": 0,
                                "skipped_ineligible": 0, "failed": 1}
    assert result["failed"][0]["user_id"] == ids[1]
    stored = await _certs(job_sessions, event.id)  # another session: really committed
    assert sorted(c.user_id for c in stored) == [ids[0], ids[2]]


async def test_progress_after_every_person_and_a_failing_callback_is_ignored(db_session):
    event, ids = await _setup(db_session)
    seen = []

    async def progress(done, total, counts, failures):
        seen.append((done, total, counts["issued"]))
        raise RuntimeError("progress store down")

    result = await CPECertificateService(db_session).bulk_issue(
        event_id=event.id, user_ids=ids, issued_by_user_id=None, skip_eligibility=True, progress=progress,
    )
    assert seen == [(1, 3, 1), (2, 3, 2), (3, 3, 3)]
    assert result["counts"]["issued"] == 3


async def test_running_again_skips_people_who_already_have_one(db_session):
    event, ids = await _setup(db_session)
    service = CPECertificateService(db_session)
    await service.bulk_issue(event_id=event.id, user_ids=ids[:2], issued_by_user_id=None, skip_eligibility=True)
    result = await service.bulk_issue(event_id=event.id, user_ids=ids, issued_by_user_id=None, skip_eligibility=True)
    assert (result["counts"]["skipped_existing"], result["counts"]["issued"]) == (2, 1)


async def test_a_certificate_whose_pdf_failed_is_counted(db_session, monkeypatch):
    event, ids = await _setup(db_session, n=1)

    async def broken(self, *a):
        raise RuntimeError("gotenberg 500")
    monkeypatch.setattr(CPECertificateService, "_generate_and_upload_pdf", broken)
    result = await CPECertificateService(db_session).bulk_issue(
        event_id=event.id, user_ids=ids, issued_by_user_id=None, skip_eligibility=True,
    )
    assert (result["counts"]["issued"], result["counts"]["issued_without_pdf"]) == (1, 1)


async def test_regenerate_commits_each_pdf_and_keeps_going_after_a_failure(db_session, job_sessions, monkeypatch):
    event, ids = await _setup(db_session)
    event_id = event.id  # the service's rollback expires objects in this shared session

    async def no_pdf(self, *a):
        raise RuntimeError("gotenberg down")
    monkeypatch.setattr(CPECertificateService, "_generate_and_upload_pdf", no_pdf)
    await CPECertificateService(db_session).bulk_issue(
        event_id=event_id, user_ids=ids, issued_by_user_id=None, skip_eligibility=True,
    )
    numbers = sorted(c.certificate_number for c in await _certs(job_sessions, event_id))

    async def flaky(self, certificate, user, event):
        if certificate.certificate_number == numbers[0]:
            raise RuntimeError("one bad pdf")
        return f"certificates/x/{certificate.certificate_number}.pdf"
    monkeypatch.setattr(CPECertificateService, "_generate_and_upload_pdf", flaky)
    result = await CPECertificateService(db_session).bulk_regenerate_pdfs(event_id=event_id)

    assert result["counts"] == {"regenerated": 2, "skipped_revoked": 0, "failed": 1}
    assert result["failed"][0]["certificate_number"] == numbers[0]
    with_pdf = {c.certificate_number for c in await _certs(job_sessions, event_id) if c.pdf_storage_key}
    assert with_pdf == set(numbers[1:])


# ------------------------------------------------------------------- runner

async def test_issue_job_runs_in_background_and_succeeds(db_session, job_sessions):
    event, ids = await _setup(db_session)
    job = await jobs.start_issue_job(db_session, event.id, ids + ids[:1], actor_user_id=None, skip_eligibility=True)
    assert (job.status, job.kind, job.total) == ("running", "issue", 3)  # repeats dropped
    await jobs.wait_for_running_tasks()

    done = await _job(job_sessions, job.id)
    assert done.status == CPEJobStatus.SUCCEEDED.value and done.finished_at is not None
    assert (done.done, done.total) == (3, 3)
    assert done.counts["issued"] == 3 and done.failures == []
    assert len(await _certs(job_sessions, event.id)) == 3


async def test_progress_is_visible_from_another_session_while_running(db_session, job_sessions):
    event, ids = await _setup(db_session)
    reached, release = asyncio.Event(), asyncio.Event()

    async def slow_bulk(self, *, progress=None, **kw):
        await progress(1, 3, {"issued": 1}, [])
        reached.set()
        await release.wait()
        return {"issued": [], "failed": [], "counts": {"issued": 1}}

    with patch.object(CPECertificateService, "bulk_issue", slow_bulk):
        job = await jobs.start_issue_job(db_session, event.id, ids, actor_user_id=None)
        await asyncio.wait_for(reached.wait(), 5)
        mid = await _job(job_sessions, job.id)
        assert (mid.status, mid.done, mid.total, mid.counts) == ("running", 1, 3, {"issued": 1})
        release.set()
        await jobs.wait_for_running_tasks()
    assert (await _job(job_sessions, job.id)).status == "succeeded"


async def test_failures_make_the_job_partial(db_session, job_sessions):
    event, ids = await _setup(db_session, n=2)

    async def issue(self, user_id, *a, **kw):
        raise RuntimeError("nope")

    with patch.object(CPECertificateService, "issue_certificate", issue):
        job = await jobs.start_issue_job(db_session, event.id, ids, actor_user_id=None, skip_eligibility=True)
        await jobs.wait_for_running_tasks()
    done = await _job(job_sessions, job.id)
    assert done.status == CPEJobStatus.PARTIAL.value
    assert [f["user_id"] for f in done.failures] == ids
    assert done.counts["failed"] == 2


async def test_an_exception_fails_the_job_with_the_error(db_session, job_sessions):
    event, ids = await _setup(db_session)

    async def broken(self, **kw):
        raise RuntimeError("database went away")

    with patch.object(CPECertificateService, "bulk_issue", broken):
        job = await jobs.start_issue_job(db_session, event.id, ids, actor_user_id=None)
        await jobs.wait_for_running_tasks()
    done = await _job(job_sessions, job.id)
    assert done.status == CPEJobStatus.FAILED.value
    assert "database went away" in done.error


async def test_regenerate_job_fails_when_gotenberg_never_comes_up(db_session, job_sessions, monkeypatch):
    event, _ = await _setup(db_session)

    async def not_ready():
        class Manager:
            enabled = False
        return Manager(), False
    monkeypatch.setattr(jobs, "_start_gotenberg", not_ready)
    job = await jobs.start_regenerate_job(db_session, event.id, actor_user_id=None)
    await jobs.wait_for_running_tasks()
    done = await _job(job_sessions, job.id)
    assert done.status == "failed" and "Gotenberg" in done.error


async def test_only_one_running_job_per_event(db_session):
    event, ids = await _setup(db_session)
    release = asyncio.Event()

    async def waiting(self, **kw):
        await release.wait()
        return {"issued": [], "failed": [], "counts": {}}

    with patch.object(CPECertificateService, "bulk_issue", waiting):
        first = await jobs.start_issue_job(db_session, event.id, ids, actor_user_id=None)
        with pytest.raises(jobs.CPEJobInProgressError) as exc:
            await jobs.start_regenerate_job(db_session, event.id, actor_user_id=None)
        assert exc.value.job.id == first.id
        release.set()
        await jobs.wait_for_running_tasks()


async def test_stale_running_job_reads_as_interrupted_and_running_again_resumes(db_session, job_sessions):
    event, ids = await _setup(db_session)
    await CPECertificateService(db_session).bulk_issue(
        event_id=event.id, user_ids=ids[:1], issued_by_user_id=None, skip_eligibility=True,
    )
    old = datetime.now(timezone.utc) - jobs.STALE_AFTER - timedelta(minutes=1)
    stale = CPEJob(event_id=event.id, kind="issue", status="running", total=3, done=1, counts={}, failures=[],
                   started_at=old, heartbeat_at=old)
    db_session.add(stale)
    await db_session.commit()

    assert (await jobs.get_latest_job(db_session, event.id)).status == CPEJobStatus.INTERRUPTED.value

    resumed = await jobs.start_issue_job(db_session, event.id, ids, actor_user_id=None, skip_eligibility=True)
    await jobs.wait_for_running_tasks()
    done = await _job(job_sessions, resumed.id)
    assert done.status == "succeeded"
    assert (done.counts["skipped_existing"], done.counts["issued"]) == (1, 2)


async def test_startup_marks_running_jobs_interrupted(db_session, job_sessions):
    event, _ = await _setup(db_session)
    db_session.add(CPEJob(event_id=event.id, kind="issue", status="running", total=1, done=0, counts={}, failures=[]))
    await db_session.commit()

    assert await jobs.mark_stale_jobs_interrupted() == 1
    async with job_sessions() as s:
        statuses = (await s.execute(select(CPEJob.status).where(CPEJob.event_id == event.id))).scalars().all()
    assert statuses == ["interrupted"]


# ------------------------------------------------------------------- routes

async def test_bulk_issue_route_returns_202_then_job_shows_result(authenticated_admin_client, db_session):
    event, ids = await _setup(db_session)
    resp = await authenticated_admin_client.post(
        "/api/admin/cpe/issue/bulk", json={"event_id": event.id, "user_ids": ids, "skip_eligibility": True},
    )
    assert resp.status_code == 202
    job = resp.json()["job"]
    assert (job["status"], job["kind"], job["total"]) == ("running", "issue", 3)

    await jobs.wait_for_running_tasks()
    by_id = (await authenticated_admin_client.get(f"/api/admin/cpe/jobs/{job['id']}")).json()["job"]
    assert by_id["status"] == "succeeded" and by_id["counts"]["issued"] == 3
    latest = (await authenticated_admin_client.get(f"/api/admin/cpe/events/{event.id}/jobs/latest")).json()["job"]
    assert latest["id"] == job["id"]


async def test_bulk_regenerate_route_returns_202(authenticated_admin_client, db_session):
    event, _ = await _setup(db_session)
    resp = await authenticated_admin_client.post(
        "/api/admin/cpe/certificates/regenerate/bulk", json={"event_id": event.id},
    )
    assert resp.status_code == 202 and resp.json()["job"]["kind"] == "regenerate"
    await jobs.wait_for_running_tasks()
    job = (await authenticated_admin_client.get(f"/api/admin/cpe/events/{event.id}/jobs/latest")).json()["job"]
    assert job["status"] == "succeeded" and job["counts"]["regenerated"] == 0


async def test_routes_refuse_while_a_job_runs(authenticated_admin_client, db_session):
    event, ids = await _setup(db_session)
    release = asyncio.Event()

    async def waiting(self, **kw):
        await release.wait()
        return {"issued": [], "failed": [], "counts": {}}

    with patch.object(CPECertificateService, "bulk_issue", waiting):
        body = {"event_id": event.id, "user_ids": ids, "skip_eligibility": True}
        assert (await authenticated_admin_client.post("/api/admin/cpe/issue/bulk", json=body)).status_code == 202
        assert (await authenticated_admin_client.post("/api/admin/cpe/issue/bulk", json=body)).status_code == 409
        regen = await authenticated_admin_client.post(
            "/api/admin/cpe/certificates/regenerate/bulk", json={"event_id": event.id})
        assert regen.status_code == 409
        single = await authenticated_admin_client.post(
            "/api/admin/cpe/issue", json={"event_id": event.id, "user_id": ids[0], "skip_eligibility": True})
        assert single.status_code == 409
        release.set()
        await jobs.wait_for_running_tasks()


async def test_bulk_routes_validate_the_event_and_the_list(authenticated_admin_client, db_session):
    event, ids = await _setup(db_session)
    archived, _ = await _setup(db_session, n=0, name="Archived CPE Event", is_archived=True)
    post = authenticated_admin_client.post
    assert (await post("/api/admin/cpe/issue/bulk", json={"event_id": 99999, "user_ids": ids})).status_code == 404
    assert (await post("/api/admin/cpe/issue/bulk", json={"event_id": archived.id, "user_ids": ids})).status_code == 400
    assert (await post("/api/admin/cpe/issue/bulk", json={"event_id": event.id, "user_ids": []})).status_code == 400
    assert (await post("/api/admin/cpe/certificates/regenerate/bulk", json={"event_id": 99999})).status_code == 404


async def test_latest_is_null_before_any_job(authenticated_admin_client, db_session):
    event, _ = await _setup(db_session, n=0)
    resp = await authenticated_admin_client.get(f"/api/admin/cpe/events/{event.id}/jobs/latest")
    assert resp.status_code == 200 and resp.json() == {"job": None}
