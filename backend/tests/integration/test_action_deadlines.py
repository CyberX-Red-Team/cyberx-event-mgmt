"""Strict or lenient action deadlines (#137), and re-adding a revoked participant.

- Strict, past the deadline: respond returns 409, the action is expired and
  confirmed_in_person is unchanged. pending-count, my-actions and the admin
  statistics expire overdue strict actions when read.
- Lenient past the deadline, and strict before it: respond works.
- The flag is set at batch creation (strict needs a deadline), copied by
  assign, and switchable per batch: strict expires overdue rows now, lenient
  reopens the rows the deadline expired (not ones an archive closed).
- Assign reopens a participant's revoked (cancelled) action instead of
  skipping it; pending, answered and expired ones are still skipped.
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.audit_log import AuditLog
from app.models.event import EventParticipation
from app.models.participant_action import ParticipantAction
from app.models.user import User
from app.utils.security import hash_password
from tests.personal_data_seed import make_event, make_user

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

PAST = timedelta(hours=-1)
FUTURE = timedelta(days=2)


def _at(delta):
    return datetime.now(timezone.utc) + delta


async def _participant(db, event, email, in_person=False):
    u = await make_user(db, email, password_hash=hash_password("pw-12345"), is_active=True,
                        confirmed="YES", confirmed_in_person=in_person)
    db.add(EventParticipation(user_id=u.id, event_id=event.id, status="confirmed"))
    await db.commit()
    return u


async def _action(db, user, event, *, deadline=None, strict=False, status="pending",
                  kind="in_person_attendance", batch="action_batch137"):
    a = ParticipantAction(user_id=user.id, event_id=event.id, action_type=kind, batch_id=batch,
                          title="Will you attend in person?", status=status,
                          deadline=_at(deadline) if deadline is not None else None,
                          deadline_strict=strict)
    db.add(a)
    await db.commit()
    return a.id


async def _status(db, action_id):
    db.expire_all()
    return (await db.execute(select(ParticipantAction.status)
                             .where(ParticipantAction.id == action_id))).scalar_one()


async def _in_person(db, user_id):
    db.expire_all()
    return (await db.execute(select(User.confirmed_in_person).where(User.id == user_id))).scalar_one()


async def _login(client, email):
    client.cookies.clear()
    r = await client.post("/api/auth/login", json={"username": email, "password": "pw-12345"})
    assert r.status_code == 200, r.text
    client.cookies.set("session_token", r.cookies.get("session_token"))


async def _respond(client, action_id, status="confirmed"):
    return await client.post(f"/api/participants/actions/{action_id}/respond", json={"status": status})


# ─── respond ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("answer", ["confirmed", "declined"])
async def test_strict_past_deadline_is_refused_and_expired(client, db_session, active_event, answer):
    u = await _participant(db_session, active_event, "strict.late@example.org", in_person=True)
    uid = u.id
    action_id = await _action(db_session, u, active_event, deadline=PAST, strict=True)

    await _login(client, u.email)
    r = await _respond(client, action_id, answer)

    assert r.status_code == 409, r.text
    assert r.json()["detail"] == "The deadline for this action has passed"
    assert await _status(db_session, action_id) == "expired"
    assert await _in_person(db_session, uid) is True  # untouched


async def test_lenient_past_deadline_still_accepted(client, db_session, active_event):
    u = await _participant(db_session, active_event, "lenient.late@example.org")
    uid = u.id
    action_id = await _action(db_session, u, active_event, deadline=PAST, strict=False)

    await _login(client, u.email)
    r = await _respond(client, action_id)

    assert r.status_code == 200, r.text
    assert await _status(db_session, action_id) == "confirmed"
    assert await _in_person(db_session, uid) is True


async def test_strict_before_deadline_accepted(client, db_session, active_event):
    u = await _participant(db_session, active_event, "strict.early@example.org")
    action_id = await _action(db_session, u, active_event, deadline=FUTURE, strict=True)

    await _login(client, u.email)
    r = await _respond(client, action_id, "declined")

    assert r.status_code == 200, r.text
    assert await _status(db_session, action_id) == "declined"


# ─── expiry on read ──────────────────────────────────────────────────

async def test_pending_count_and_my_actions_expire_overdue_strict(client, db_session, active_event):
    u = await _participant(db_session, active_event, "reader@example.org", in_person=True)
    uid = u.id
    overdue = await _action(db_session, u, active_event, deadline=PAST, strict=True, batch="b1")
    lenient = await _action(db_session, u, active_event, deadline=PAST, strict=False, batch="b2")
    open_ = await _action(db_session, u, active_event, deadline=FUTURE, strict=True, batch="b3")

    await _login(client, u.email)
    assert (await client.get("/api/participants/actions/pending-count")).json()["pending_count"] == 2
    mine = {a["id"]: a for a in (await client.get("/api/participants/actions/my-actions")).json()}

    assert mine[overdue]["status"] == "expired"
    assert mine[lenient]["status"] == "pending" and mine[lenient]["deadline_strict"] is False
    assert mine[open_]["status"] == "pending" and mine[open_]["deadline_strict"] is True
    assert await _in_person(db_session, uid) is True


async def test_admin_statistics_expire_and_show_mode(authenticated_admin_client, db_session, active_event):
    a = await _participant(db_session, active_event, "stat.a@example.org")
    b = await _participant(db_session, active_event, "stat.b@example.org")
    await _action(db_session, a, active_event, deadline=PAST, strict=True)
    await _action(db_session, b, active_event, deadline=PAST, strict=True, status="confirmed")

    r = await authenticated_admin_client.get("/api/admin/actions/statistics",
                                             params={"event_id": active_event.id})

    assert r.status_code == 200, r.text
    (row,) = r.json()
    assert (row["pending"], row["expired"], row["confirmed"]) == (0, 1, 1)
    assert row["deadline_strict"] is True and row["deadline"]


# ─── admin create / assign / switch ──────────────────────────────────

async def test_create_strict_batch_and_assign_copies_it(authenticated_admin_client, db_session, active_event):
    c = authenticated_admin_client
    a = await _participant(db_session, active_event, "create.a@example.org")
    b = await _participant(db_session, active_event, "create.b@example.org")
    a_id, b_id = a.id, b.id

    r = await c.post("/api/admin/actions/bulk", json={
        "action_type": "custom", "title": "Sign the waiver", "user_ids": [a_id],
        "deadline": _at(FUTURE).isoformat(), "deadline_strict": True, "send_notification": False})
    assert r.status_code == 200, r.text
    batch = (await db_session.execute(select(ParticipantAction.batch_id)
                                      .where(ParticipantAction.user_id == a_id))).scalar_one()

    r = await c.post("/api/admin/actions/assign",
                     json={"batch_id": batch, "user_ids": [b_id], "send_notification": False})
    assert r.status_code == 200, r.text

    db_session.expire_all()
    rows = (await db_session.execute(select(ParticipantAction.user_id, ParticipantAction.deadline_strict)
                                     .where(ParticipantAction.batch_id == batch))).all()
    assert dict(rows) == {a_id: True, b_id: True}


async def test_strict_without_deadline_is_400(authenticated_admin_client, db_session, active_event):
    a = await _participant(db_session, active_event, "nodeadline@example.org")
    r = await authenticated_admin_client.post("/api/admin/actions/bulk", json={
        "action_type": "custom", "title": "x", "user_ids": [a.id],
        "deadline_strict": True, "send_notification": False})
    assert r.status_code == 400, r.text


async def test_switch_to_strict_expires_and_back_to_lenient_reopens(
    authenticated_admin_client, db_session, active_event
):
    c = authenticated_admin_client
    a = await _participant(db_session, active_event, "switch.a@example.org", in_person=True)
    b = await _participant(db_session, active_event, "switch.b@example.org")
    a_uid = a.id
    pending = await _action(db_session, a, active_event, deadline=PAST)
    answered = await _action(db_session, b, active_event, deadline=PAST, status="declined")

    r = await c.post("/api/admin/actions/batch-deadline",
                     json={"batch_id": "action_batch137", "deadline_strict": True})
    assert r.status_code == 200, r.text
    assert (r.json()["expired"], r.json()["reopened"]) == (1, 0)
    assert await _status(db_session, pending) == "expired"
    assert await _status(db_session, answered) == "declined"
    assert await _in_person(db_session, a_uid) is True

    r = await c.post("/api/admin/actions/batch-deadline",
                     json={"batch_id": "action_batch137", "deadline_strict": False})
    assert r.status_code == 200, r.text
    assert (r.json()["expired"], r.json()["reopened"]) == (0, 1)
    assert await _status(db_session, pending) == "pending"
    assert await _status(db_session, answered) == "declined"

    audit = (await db_session.execute(select(AuditLog).where(AuditLog.action == "action_deadline_mode"))).scalars().all()
    assert len(audit) == 2


async def test_lenient_does_not_reopen_archived_events_actions(authenticated_admin_client, db_session):
    event = await make_event(db_session, "Archived", year=2030, is_active=False, is_archived=True)
    u = await _participant(db_session, event, "archived@example.org")
    action_id = await _action(db_session, u, event, deadline=PAST, strict=True, status="expired")

    r = await authenticated_admin_client.post("/api/admin/actions/batch-deadline",
                                              json={"batch_id": "action_batch137", "deadline_strict": False})

    assert r.status_code == 200, r.text
    assert r.json()["reopened"] == 0
    assert await _status(db_session, action_id) == "expired"


async def test_batch_deadline_errors(authenticated_admin_client, db_session, active_event):
    c = authenticated_admin_client
    u = await _participant(db_session, active_event, "errors@example.org")
    await _action(db_session, u, active_event, batch="no_deadline")

    r = await c.post("/api/admin/actions/batch-deadline", json={"batch_id": "nope", "deadline_strict": True})
    assert r.status_code == 404
    r = await c.post("/api/admin/actions/batch-deadline", json={"batch_id": "no_deadline", "deadline_strict": True})
    assert r.status_code == 400


# ─── re-adding a revoked participant ─────────────────────────────────

async def test_assign_reopens_revoked_and_skips_others(authenticated_admin_client, db_session, active_event):
    c = authenticated_admin_client
    users = [await _participant(db_session, active_event, f"readd.{n}@example.org")
             for n in ("revoked", "pending", "answered", "expired", "new")]
    revoked, pending, answered, expired, new = users
    new_id = new.id
    ids = {
        "revoked": await _action(db_session, revoked, active_event, deadline=FUTURE, status="cancelled"),
        "pending": await _action(db_session, pending, active_event, deadline=FUTURE),
        "answered": await _action(db_session, answered, active_event, deadline=FUTURE, status="confirmed"),
        "expired": await _action(db_session, expired, active_event, deadline=FUTURE, status="expired"),
    }
    row = await db_session.get(ParticipantAction, ids["revoked"])
    row.responded_at, row.response_note = datetime.now(timezone.utc), "old note"
    await db_session.commit()

    r = await c.post("/api/admin/actions/assign", json={
        "batch_id": "action_batch137", "user_ids": [u.id for u in users], "send_notification": False})

    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["actions_created"], body["actions_reopened"]) == (1, 1)
    assert await _status(db_session, ids["revoked"]) == "pending"
    assert await _status(db_session, ids["pending"]) == "pending"
    assert await _status(db_session, ids["answered"]) == "confirmed"
    assert await _status(db_session, ids["expired"]) == "expired"
    db_session.expire_all()
    reopened = await db_session.get(ParticipantAction, ids["revoked"])
    assert reopened.responded_at is None and reopened.response_note is None
    assert (await db_session.execute(select(ParticipantAction.status).where(
        ParticipantAction.batch_id == "action_batch137", ParticipantAction.user_id == new_id))).scalar_one() == "pending"


async def test_assign_only_already_open_is_noop(authenticated_admin_client, db_session, active_event):
    u = await _participant(db_session, active_event, "noop@example.org")
    await _action(db_session, u, active_event)
    r = await authenticated_admin_client.post("/api/admin/actions/assign", json={
        "batch_id": "action_batch137", "user_ids": [u.id], "send_notification": False})
    assert r.status_code == 200, r.text
    assert r.json()["actions_created"] == 0
