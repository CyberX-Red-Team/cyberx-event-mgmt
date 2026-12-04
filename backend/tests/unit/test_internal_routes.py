"""Internal job/webhook endpoints used by the Cloudflare Workers."""
import asyncio
import re
from pathlib import Path

import pytest

from app.api.routes import internal
from app.config import get_settings
from app.models.scheduler_status import SchedulerStatus  # registers the table
from app.tasks.registry import JOBS

SECRET = "internal-test-secret"
HEADERS = {internal.AUTH_HEADER: SECRET}


@pytest.fixture
def secret(monkeypatch):
    monkeypatch.setattr(get_settings(), "INTERNAL_API_SECRET", SECRET)
    # _record_run opens its own session against the real DATABASE_URL; stub it.
    async def no_record(*args, **kwargs):
        return None
    monkeypatch.setattr(internal, "_record_run", no_record)
    internal._job_locks.clear()
    yield


async def test_disabled_when_secret_unset(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "INTERNAL_API_SECRET", "")
    resp = await client.get("/api/internal/jobs", headers=HEADERS)
    assert resp.status_code == 404


async def test_rejects_wrong_secret(client, secret):
    resp = await client.get("/api/internal/jobs", headers={internal.AUTH_HEADER: "nope"})
    assert resp.status_code == 401
    resp = await client.get("/api/internal/jobs")
    assert resp.status_code == 401


async def test_lists_jobs(client, secret):
    resp = await client.get("/api/internal/jobs", headers=HEADERS)
    assert resp.status_code == 200
    names = {j["name"] for j in resp.json()["jobs"]}
    assert names == set(JOBS)


async def test_unknown_job_404(client, secret):
    resp = await client.post("/api/internal/jobs/does_not_exist", headers=HEADERS)
    assert resp.status_code == 404


async def test_runs_job_with_passes(client, secret, monkeypatch):
    calls = []

    async def fake():
        calls.append(1)

    monkeypatch.setitem(JOBS, "session_cleanup", JOBS["session_cleanup"].__class__(
        "session_cleanup", fake, False, "test"))
    resp = await client.post("/api/internal/jobs/session_cleanup?passes=3&pass_interval=0", headers=HEADERS)
    assert resp.status_code == 200
    assert resp.json()["passes"] == 3
    assert len(calls) == 3


async def test_job_failure_returns_500(client, secret, monkeypatch):
    async def boom():
        raise RuntimeError("job exploded")

    monkeypatch.setitem(JOBS, "session_cleanup", JOBS["session_cleanup"].__class__(
        "session_cleanup", boom, False, "test"))
    resp = await client.post("/api/internal/jobs/session_cleanup", headers=HEADERS)
    assert resp.status_code == 500


async def test_overlapping_run_returns_409(client, secret):
    lock = internal._job_locks.setdefault("session_cleanup", asyncio.Lock())
    await lock.acquire()
    try:
        resp = await client.post("/api/internal/jobs/session_cleanup", headers=HEADERS)
        assert resp.status_code == 409
    finally:
        lock.release()


async def test_passes_bounded(client, secret):
    resp = await client.post("/api/internal/jobs/session_cleanup?passes=50", headers=HEADERS)
    assert resp.status_code == 422


async def test_keycloak_from_queue(client, secret, db_session):
    resp = await client.post(
        "/api/internal/webhooks/keycloak",
        json={"type": "access.LOGOUT", "authDetails": {"username": "someone"}},
        headers=HEADERS,
    )
    assert resp.status_code == 200
    assert resp.json()["event"] == "access.LOGOUT"


async def test_keycloak_from_queue_non_object_is_400(client, secret):
    resp = await client.post("/api/internal/webhooks/keycloak", json=[1, 2], headers=HEADERS)
    assert resp.status_code == 400


async def test_keycloak_from_queue_failure_is_500(client, secret, monkeypatch):
    from app.api.routes import webhooks

    async def boom(data, db):
        raise RuntimeError("db down")

    monkeypatch.setattr(webhooks, "handle_keycloak_event", boom)
    resp = await client.post("/api/internal/webhooks/keycloak", json={"type": "x"}, headers=HEADERS)
    assert resp.status_code == 500


async def test_sendgrid_from_queue(client, secret):
    resp = await client.post(
        "/api/internal/webhooks/sendgrid",
        json=[{"email": "q@example.com", "event": "processed", "sg_event_id": "q1"}],
        headers=HEADERS,
    )
    assert resp.status_code == 200
    assert resp.json()["inserted"] == 1


def test_cron_schedule_names_match_registry():
    """cloudflare/workers/cron/src/schedule.ts must only reference registered jobs."""
    schedule = (Path(__file__).resolve().parents[3] / "cloudflare" / "workers" / "cron"
                / "src" / "schedule.ts").read_text()
    names = set(re.findall(r'job:\s*"([a-z_]+)"', schedule))
    assert names, "no jobs found in schedule.ts"
    assert names == set(JOBS), f"mismatch: ts-only={names - set(JOBS)}, py-only={set(JOBS) - names}"


# ------------------------------------------------------------ scheduler mode

async def test_external_mode_registers_only_heartbeat(monkeypatch):
    from app.tasks import scheduler as sched_mod

    monkeypatch.setattr(get_settings(), "SCHEDULER_MODE", "external")
    monkeypatch.setattr(sched_mod, "scheduler", None)

    async def no_status():
        return None

    monkeypatch.setattr(sched_mod, "update_scheduler_status", no_status)
    await sched_mod.start_scheduler()
    try:
        ids = {j.id for j in sched_mod.get_scheduler().get_jobs()}
        assert ids == {"scheduler_status_heartbeat"}
    finally:
        await sched_mod.stop_scheduler()


async def test_apscheduler_mode_registers_all_jobs(monkeypatch):
    from app.tasks import scheduler as sched_mod

    monkeypatch.setattr(get_settings(), "SCHEDULER_MODE", "apscheduler")
    monkeypatch.setattr(sched_mod, "scheduler", None)

    async def no_status():
        return None

    monkeypatch.setattr(sched_mod, "update_scheduler_status", no_status)
    await sched_mod.start_scheduler()
    try:
        ids = {j.id for j in sched_mod.get_scheduler().get_jobs()}
        # Every registry job except the second scheduler's runs under APScheduler here.
        assert set(JOBS) - {"instance_full_sync"} <= ids
    finally:
        await sched_mod.stop_scheduler()


@pytest.mark.asyncio
async def test_record_run_keeps_every_job(async_engine, monkeypatch):
    """Each job's status survives other jobs recording (no lost updates).

    On Postgres (TEST_DATABASE_URL) the runs are recorded concurrently, as the
    cron Worker does; the row lock keeps every entry. SQLite runs them in turn.
    """
    import app.database as database
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker

    factory = async_sessionmaker(async_engine, expire_on_commit=False)
    monkeypatch.setattr(database, "AsyncSessionLocal", factory)
    names = sorted(JOBS)

    if async_engine.dialect.name == "postgresql":
        await asyncio.gather(*(internal._record_run(n, True, 1, None) for n in names))
    else:
        for n in names:
            await internal._record_run(n, True, 1, None)
    await internal._record_run(names[0], False, 2, "boom")  # update in place

    async with factory() as s:
        row = (await s.execute(select(SchedulerStatus).where(
            SchedulerStatus.service_name == internal.EXTERNAL_STATUS_SERVICE))).scalar_one()
    by_id = {j["id"]: j for j in row.jobs}
    assert sorted(by_id) == names
    assert by_id[names[0]]["ok"] is False and by_id[names[0]]["error"] == "boom"
