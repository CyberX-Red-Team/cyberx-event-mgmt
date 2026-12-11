"""Archive deletes the event's whole VPN pool, and the event-aware delete modes (#46, PR 2).

8.  Archiving A deletes every A row (unassigned, RESERVED, on a soft-deleted
    instance, burned by cycling, of a removed participant, an orphan
    reservation) plus legacy unscoped rows on A's instances or participants.
    B rows survive, even one held by a participant of A, and so do other
    unscoped rows. The preview counts match the real run.
9.  An R2 file that won't delete keeps its row and is listed in the archive's
    failures; a second run deletes it.
10. Progress is reported per chunk (more than CHUNK_SIZE rows).
11. Delete jobs: by_event deletes only that event's pool, unscoped only NULL
    rows; a count mismatch is 409 at the route; delete-all needs the phrase.
13. The same archive test runs on Postgres when TEST_DATABASE_URL points there
    (the IN / IS NULL union, and the user FK's SET NULL on a hard delete).

R2 is faked at the client boundary (``R2Client.from_settings``); no service
class is mocked.
"""
import itertools
import uuid
from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log import AuditLog
from app.models.event import Event, EventParticipation, ParticipationStatus, generate_slug
from app.models.instance import Instance
from app.models.user import User, UserRole
from app.models.vpn import VPNCredential
from app.models.vpn_delete_job import VPNDeleteJob, VPNDeleteJobMode
from app.services.event_archive_service import EventArchiveService
from app.services.vpn_delete_service import (
    CHUNK_SIZE,
    DeleteCountMismatch,
    VPNDeleteService,
    delete_credentials_chunked,
)
from app.utils.r2_client import R2Client
from app.utils.security import hash_password

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


# --------------------------------------------------------------------------- fixtures

class FakeR2:
    """In-memory R2; keys in ``fail`` refuse to delete (False)."""

    def __init__(self):
        self.storage: dict[str, bytes] = {}
        self.fail: set[str] = set()
        self.deleted: list[str] = []
        self.bucket = "test-bucket"

    def put_object(self, key, data, content_type=None):
        self.storage[key] = bytes(data)
        return True

    def get_object(self, key):
        return self.storage.get(key)

    def delete_object(self, key):
        if key in self.fail:
            return False
        self.deleted.append(key)
        self.storage.pop(key, None)
        return True


@pytest.fixture
def r2(monkeypatch):
    fake = FakeR2()
    monkeypatch.setattr(R2Client, "from_settings", classmethod(lambda cls: fake))
    return fake


_n = itertools.count()


def _vpn(event_id, assignment_type="USER_REQUESTABLE", **kw):
    i = next(_n)
    kw.setdefault("is_available", True)
    return VPNCredential(
        interface_ip=f"10.251.{i // 250}.{i % 250 + 2}/32", ipv4_address=f"10.251.{i // 250}.{i % 250 + 2}",
        private_key=f"key-{uuid.uuid4().hex}", endpoint="vpn.example.org:51820",
        key_type="vpn", assignment_type=assignment_type, event_id=event_id,
        r2_key=f"vpn-configs/t-{i}.conf", **kw,
    )


async def _event(db, name, year, *, active=False):
    e = Event(name=name, slug=generate_slug(name), year=year,
              start_date=date(year, 6, 1), end_date=date(year, 6, 7),
              is_active=active, is_archived=False, terms_version="1.0")
    db.add(e)
    await db.flush()
    return e


async def _user(db, tag):
    u = User(email=f"{tag}@example.org", email_normalized=f"{tag}@example.org",
             first_name="Test", last_name=tag, country="USA",
             password_hash=hash_password("x" * 12), role=UserRole.INVITEE.value,
             is_active=True)
    db.add(u)
    await db.flush()
    return u


async def _instance(db, event_id, status):
    inst = Instance(name=f"i-{uuid.uuid4().hex[:6]}", provider="digitalocean", image_id="x",
                    status=status, provider_instance_id=uuid.uuid4().hex[:10], event_id=event_id)
    db.add(inst)
    await db.flush()
    return inst


async def _ids_left(db, ids):
    db.expire_all()
    return set((await db.execute(select(VPNCredential.id).where(VPNCredential.id.in_(ids)))).scalars())


async def _seed(db):
    """Event A (to archive) and B (next event), one participant P of A, and a
    VPN of every kind. Returns (a_id, doomed ids, surviving ids, r2 keys of doomed)."""
    a = await _event(db, "Archive A 2030", 2030)
    b = await _event(db, "Next B 2031", 2031, active=True)
    p = await _user(db, "vpn-archive-participant")
    gone = await _user(db, "vpn-archive-removed")
    db.add_all([
        EventParticipation(user_id=p.id, event_id=a.id, status=ParticipationStatus.CONFIRMED.value),
        EventParticipation(user_id=gone.id, event_id=a.id, status=ParticipationStatus.CONFIRMED.value),
    ])
    # Instances already soft-deleted, so the cascade doesn't call a provider.
    dead = await _instance(db, a.id, "DELETED")
    cycled = await _instance(db, a.id, "DELETED")

    doomed = {
        "unassigned": _vpn(a.id),
        "reserved": _vpn(a.id, "RESERVED"),
        "on_deleted_instance": _vpn(a.id, "INSTANCE_AUTO_ASSIGN", is_available=False,
                                    assigned_to_instance_id=dead.id),
        "burned_by_cycle": _vpn(a.id, "INSTANCE_AUTO_ASSIGN", is_available=False,
                                assigned_to_instance_id=cycled.id),
        "removed_participant": _vpn(a.id, is_available=False, assigned_to_user_id=gone.id),
        "orphan_reservation": _vpn(a.id, "INSTANCE_AUTO_ASSIGN", is_available=False),
        "legacy_on_instance": _vpn(None, "INSTANCE_AUTO_ASSIGN", is_available=False,
                                   assigned_to_instance_id=dead.id),
        "legacy_participant": _vpn(None, is_available=False, assigned_to_user_id=p.id),
    }
    survivors = {
        "b_held_by_participant_of_a": _vpn(b.id, is_available=False, assigned_to_user_id=p.id),
        "b_unassigned": _vpn(b.id),
        "unrelated_unscoped": _vpn(None),
    }
    db.add_all([*doomed.values(), *survivors.values()])
    await db.commit()

    # The removed participant's user is hard-deleted: on Postgres the FK sets
    # assigned_to_user_id NULL; the row keeps event A either way.
    gone_id = gone.id
    await db.delete(await db.get(User, gone_id))
    await db.commit()

    return (a.id, {k: v.id for k, v in doomed.items()}, {k: v.id for k, v in survivors.items()},
            [v.r2_key for v in doomed.values()])


# --------------------------------------------------------------------------- 8 / 13. archive

async def test_archive_deletes_the_whole_pool_and_only_it(db_session: AsyncSession, r2):
    a_id, doomed, survivors, doomed_keys = await _seed(db_session)
    all_ids = set(doomed.values()) | set(survivors.values())

    preview = await EventArchiveService(db_session).archive(a_id, dry_run=True)
    assert preview["vpn_creds_deleted"] == len(doomed)
    assert preview["vpn_unscoped_remaining"] == 1  # unrelated_unscoped
    assert await _ids_left(db_session, all_ids) == all_ids  # dry run deletes nothing

    service = EventArchiveService(db_session)
    counts = await service.archive(a_id)

    assert counts["vpn_creds_deleted"] == preview["vpn_creds_deleted"] == len(doomed)
    assert counts["vpn_unscoped_remaining"] == 1
    assert await _ids_left(db_session, all_ids) == set(survivors.values())
    assert sorted(r2.deleted) == sorted(doomed_keys)
    assert service.failures == []

    db_session.expire_all()
    held = await db_session.get(VPNCredential, survivors["b_held_by_participant_of_a"])
    assert held.assigned_to_user_id is not None  # another event's row is untouched


async def test_preview_without_any_vpns(db_session: AsyncSession, r2):
    a = await _event(db_session, "Empty 2032", 2032)
    db_session.add(_vpn(None))
    await db_session.commit()
    counts = await EventArchiveService(db_session).archive(a.id, dry_run=True)
    assert counts["vpn_creds_deleted"] == 0
    assert counts["vpn_unscoped_remaining"] == 1


# --------------------------------------------------------------------------- 9. R2 failure

async def test_r2_failure_keeps_row_and_rerun_deletes_it(db_session: AsyncSession, r2):
    a_id, doomed, _survivors, _keys = await _seed(db_session)
    db_session.expire_all()
    stuck = await db_session.get(VPNCredential, doomed["reserved"])
    stuck_id, stuck_key = stuck.id, stuck.r2_key
    r2.fail.add(stuck_key)

    service = EventArchiveService(db_session)
    counts = await service.archive(a_id)

    assert counts["vpn_creds_deleted"] == len(doomed) - 1
    assert await _ids_left(db_session, set(doomed.values())) == {stuck_id}
    assert service.failures == [f"VPN config file not deleted (row kept): {stuck_key}"]

    r2.fail.clear()
    rerun = EventArchiveService(db_session)
    counts = await rerun.archive(a_id)
    assert counts["vpn_creds_deleted"] == 1
    assert await _ids_left(db_session, {stuck_id}) == set()
    assert rerun.failures == []


async def test_r2_failure_lines_are_capped(db_session: AsyncSession, r2):
    a = await _event(db_session, "Many Fails 2033", 2033)
    rows = [_vpn(a.id) for _ in range(23)]
    db_session.add_all(rows)
    await db_session.commit()
    r2.fail.update(r.r2_key for r in rows)

    service = EventArchiveService(db_session)
    counts = await service.archive(a.id)
    assert counts["vpn_creds_deleted"] == 0
    assert len(service.failures) == 21
    assert service.failures[-1] == "...and 3 more VPN config files not deleted"


# --------------------------------------------------------------------------- 10. progress

async def test_progress_is_reported_per_chunk(db_session: AsyncSession, r2):
    a = await _event(db_session, "Big Pool 2034", 2034)
    total = CHUNK_SIZE + 5
    db_session.add_all([_vpn(a.id) for _ in range(total)])
    await db_session.commit()

    seen = []

    async def progress(step, state):
        if step == "vpn":
            seen.append(dict(state["vpn"]))

    counts = await EventArchiveService(db_session).archive(a.id, progress=progress)
    assert counts["vpn_creds_deleted"] == total
    assert seen == [
        {"done": 0, "total": total},
        {"done": CHUNK_SIZE, "total": total},
        {"done": total, "total": total},
    ]


async def test_chunked_helper_reports_missing_and_failed(db_session: AsyncSession):
    rows = [_vpn(None) for _ in range(3)]
    db_session.add_all(rows)
    await db_session.commit()
    ids = [r.id for r in rows]
    bad = rows[1].r2_key

    def delete_file(key):
        if key == bad:
            raise RuntimeError("boom")
        return True

    chunks = []

    async def on_chunk(done, total, chunk):
        chunks.append((done, total, list(chunk.deleted_ids)))

    result = await delete_credentials_chunked(
        db_session, ids + [987654], delete_file, parallelism=2, chunk_size=2,
        on_chunk=on_chunk, keep_rows_on_r2_failure=True,
    )
    assert sorted(result.deleted_ids) == [ids[0], ids[2]]
    assert result.missing_ids == [987654]
    assert result.failed_keys == [bad]
    assert [c[:2] for c in chunks] == [(2, 4), (4, 4)]
    assert await _ids_left(db_session, ids) == {ids[1]}


# --------------------------------------------------------------------------- 11. delete modes

async def _pools(db):
    a = await _event(db, "Del A 2035", 2035)
    b = await _event(db, "Del B 2036", 2036)
    ids = {}
    for key, event_id in (("A", a.id), ("B", b.id), ("NULL", None)):
        rows = [_vpn(event_id) for _ in range(3)]
        db.add_all(rows)
        await db.flush()
        ids[key] = {r.id for r in rows}
    await db.commit()
    return a.id, b.id, ids


async def _run(db, job_id):
    service = VPNDeleteService(db)
    job = await db.get(VPNDeleteJob, job_id)
    await service.process_job(job)
    db.expire_all()
    return await db.get(VPNDeleteJob, job_id)


async def test_delete_by_event_only_that_pool(db_session: AsyncSession, r2):
    a_id, _b_id, ids = await _pools(db_session)
    job = await VPNDeleteService(db_session).queue_delete_by_event(a_id, 3, user_id=None)
    await db_session.commit()
    assert job.mode == VPNDeleteJobMode.BY_EVENT.value
    assert job.target_ids == {"event_id": a_id}
    db_session.add(_vpn(a_id))  # added after queueing: resolved at processing time
    await db_session.commit()

    done = await _run(db_session, job.id)
    assert done.status == "completed"
    assert done.deleted_count == 4
    every = ids["A"] | ids["B"] | ids["NULL"]
    assert await _ids_left(db_session, every) == ids["B"] | ids["NULL"]


async def test_delete_unscoped_only_null_rows(db_session: AsyncSession, r2):
    _a_id, _b_id, ids = await _pools(db_session)
    job = await VPNDeleteService(db_session).queue_delete_unscoped(3, user_id=None)
    await db_session.commit()
    done = await _run(db_session, job.id)
    assert done.deleted_count == 3
    every = ids["A"] | ids["B"] | ids["NULL"]
    assert await _ids_left(db_session, every) == ids["A"] | ids["B"]


async def test_queue_refuses_count_mismatch(db_session: AsyncSession, r2):
    a_id, _b_id, _ids = await _pools(db_session)
    service = VPNDeleteService(db_session)
    with pytest.raises(DeleteCountMismatch):
        await service.queue_delete_by_event(a_id, 2, user_id=None)
    with pytest.raises(DeleteCountMismatch):
        await service.queue_delete_unscoped(4, user_id=None)


async def _login(client, user, password):
    client.cookies.clear()
    r = await client.post("/api/auth/login", json={"username": user.email, "password": password})
    assert r.status_code == 200, r.text
    client.cookies.set("session_token", r.cookies.get("session_token"))
    return client


async def test_delete_routes(client, db_session: AsyncSession, admin_user, r2):
    admin_id = admin_user.id
    a_id, _b_id, _ids = await _pools(db_session)
    await _login(client, admin_user, "admin123")

    r = await client.post("/api/vpn/delete-by-event", json={"event_id": a_id, "expected_count": 2})
    assert r.status_code == 409, r.text
    r = await client.post("/api/vpn/delete-by-event", json={"event_id": 999999, "expected_count": 0})
    assert r.status_code == 404, r.text
    r = await client.post("/api/vpn/delete-by-event", json={"event_id": a_id, "expected_count": 3})
    assert r.status_code == 200, r.text
    by_event_job = r.json()["job_id"]

    r = await client.post("/api/vpn/delete-unscoped", json={"expected_count": 1})
    assert r.status_code == 409, r.text
    r = await client.post("/api/vpn/delete-unscoped", json={"expected_count": 3})
    assert r.status_code == 200, r.text

    r = await client.get(f"/api/vpn/delete-jobs/{by_event_job}")
    assert r.status_code == 200
    assert r.json()["mode"] == "by_event" and r.json()["event_id"] == a_id

    db_session.expire_all()
    audits = (await db_session.execute(
        select(AuditLog).where(AuditLog.action == "VPN_DELETE_QUEUED", AuditLog.user_id == admin_id)
    )).scalars().all()
    assert sorted(a.details["mode"] for a in audits) == ["by_event", "unscoped"]


async def test_delete_all_needs_the_phrase(client, db_session: AsyncSession, admin_user, r2):
    await _login(client, admin_user, "admin123")
    r = await client.post("/api/vpn/delete-all")
    assert r.status_code == 422, r.text
    r = await client.post("/api/vpn/delete-all", json={"confirm": "yes"})
    assert r.status_code == 400, r.text
    db_session.expire_all()
    assert (await db_session.execute(select(VPNDeleteJob))).scalars().all() == []

    r = await client.post("/api/vpn/delete-all", json={"confirm": "DELETE ALL VPN CREDENTIALS"})
    assert r.status_code == 200, r.text
    db_session.expire_all()
    job = await db_session.get(VPNDeleteJob, r.json()["job_id"])
    assert job.mode == VPNDeleteJobMode.ALL.value


async def test_delete_routes_need_manage_pool(client, db_session: AsyncSession, invitee_user, r2):
    await _login(client, invitee_user, "invitee123")
    for url, body in (("/api/vpn/delete-by-event", {"event_id": 1, "expected_count": 0}),
                      ("/api/vpn/delete-unscoped", {"expected_count": 0}),
                      ("/api/vpn/delete-all", {"confirm": "DELETE ALL VPN CREDENTIALS"})):
        r = await client.post(url, json=body)
        assert r.status_code == 403, (url, r.text)
