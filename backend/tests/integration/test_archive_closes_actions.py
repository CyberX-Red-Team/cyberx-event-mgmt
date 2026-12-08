"""Archiving an event closes its unanswered participant actions and clears
confirmed_in_person (#48).

- Pending actions of the archived event become 'expired'; answered, cancelled and
  other events' actions are untouched. The count matches across the dry-run
  preview, the result and the audit entry.
- User.confirmed_in_person (global, set by answering an in_person_attendance
  action) is cleared for the event's participants.
- The respond route refuses (409) actions that aren't pending or whose event is
  archived, and doesn't touch confirmed_in_person.
"""
import pytest
from sqlalchemy import select

from app.models.audit_log import AuditLog
from app.models.event import EventParticipation
from app.models.participant_action import ParticipantAction
from app.models.user import User
from app.services.event_archive_service import EventArchiveService
from app.utils.security import hash_password
from tests.personal_data_seed import make_event, make_user

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _stub_externals(monkeypatch):
    # No cloud/R2 calls: the archive's DB steps still run.
    monkeypatch.setenv("STAGING_STUB_EXTERNALS", "true")


async def _action(db, user, event, status="pending", kind="in_person_attendance"):
    a = ParticipantAction(user_id=user.id, event_id=event.id, action_type=kind,
                          title="Will you attend in person?", status=status)
    db.add(a)
    await db.commit()
    return a.id


async def _participant(db, event, email, in_person=True):
    u = await make_user(db, email, password_hash=hash_password("pw-12345"), is_active=True,
                        confirmed="YES", confirmed_in_person=in_person)
    db.add(EventParticipation(user_id=u.id, event_id=event.id, status="confirmed"))
    await db.commit()
    return u


async def _statuses(db, ids):
    db.expire_all()
    rows = (await db.execute(select(ParticipantAction.id, ParticipantAction.status)
                             .where(ParticipantAction.id.in_(ids)))).all()
    return {i: s for i, s in rows}


async def _in_person(db, user_id):
    db.expire_all()
    return (await db.execute(select(User.confirmed_in_person).where(User.id == user_id))).scalar_one()


@pytest.fixture
async def seeded(db_session):
    event = await make_event(db_session, "Archive Me", year=2031, is_active=False)
    other = await make_event(db_session, "Next Year", year=2032, is_active=False)
    alice = await _participant(db_session, event, "alice@example.org")
    bob = await _participant(db_session, event, "bob@example.org", in_person=False)
    outsider = await make_user(db_session, "outsider@example.org", confirmed_in_person=True)
    ids = {
        "pending_a": await _action(db_session, alice, event),
        "pending_b": await _action(db_session, bob, event, kind="custom"),
        "confirmed": await _action(db_session, alice, event, status="confirmed", kind="custom"),
        "cancelled": await _action(db_session, bob, event, status="cancelled"),
        "other_event": await _action(db_session, alice, other),
    }
    return event, alice, bob, outsider, ids


async def test_archive_expires_pending_and_clears_in_person(db_session, seeded, admin_user):
    event, alice, bob, outsider, ids = seeded
    event_id, alice_id, outsider_id = event.id, alice.id, outsider.id  # before any expiry
    admin_id = admin_user.id

    preview = await EventArchiveService(db_session).archive(event_id, dry_run=True)
    assert preview["actions_expired"] == 2
    assert preview["in_person_cleared"] == 1
    assert set((await _statuses(db_session, ids.values())).values()) == {"pending", "confirmed", "cancelled"}
    assert await _in_person(db_session, alice_id) is True  # dry run changes nothing

    result = await EventArchiveService(db_session).archive(event_id, actor_user_id=admin_id)
    assert result["actions_expired"] == 2
    assert result["in_person_cleared"] == 1

    st = await _statuses(db_session, ids.values())
    assert st[ids["pending_a"]] == "expired"
    assert st[ids["pending_b"]] == "expired"
    assert st[ids["confirmed"]] == "confirmed"
    assert st[ids["cancelled"]] == "cancelled"
    assert st[ids["other_event"]] == "pending"

    assert await _in_person(db_session, alice_id) is False
    assert await _in_person(db_session, outsider_id) is True  # not a participant

    audit = (await db_session.execute(
        select(AuditLog).where(AuditLog.resource_id == event_id).order_by(AuditLog.id.desc())
    )).scalars().first()
    assert audit.details["actions_expired"] == 2
    assert audit.details["in_person_cleared"] == 1

    # Idempotent: a resumed/repeated run finds nothing left.
    again = await EventArchiveService(db_session)._expire_pending_actions(event_id, dry_run=False)
    assert again == 0


async def test_steps_include_actions():
    steps = EventArchiveService.STEPS
    assert steps.index("discord") < steps.index("actions") < steps.index("reset")


# --------------------------------------------------------------------------- respond route

async def _login(client, email):
    client.cookies.clear()
    r = await client.post("/api/auth/login", json={"username": email, "password": "pw-12345"})
    assert r.status_code == 200, r.text
    client.cookies.set("session_token", r.cookies.get("session_token"))


async def test_cannot_answer_archived_events_action(client, db_session):
    """Even a row left pending (e.g. archived before this fix) is closed."""
    event = await make_event(db_session, "Old", year=2030, is_active=False)
    u = await _participant(db_session, event, "late@example.org", in_person=False)
    action_id = await _action(db_session, u, event)
    event.is_archived = True
    await db_session.commit()

    await _login(client, u.email)
    r = await client.post(f"/api/participants/actions/{action_id}/respond", json={"status": "confirmed"})
    assert r.status_code == 409, r.text
    assert "over" in r.json()["detail"]
    assert (await _statuses(db_session, [action_id]))[action_id] == "pending"
    assert await _in_person(db_session, u.id) is False


@pytest.mark.parametrize("status", ["expired", "cancelled", "confirmed"])
async def test_cannot_answer_closed_action(client, db_session, active_event, status):
    u = await _participant(db_session, active_event, "closed@example.org", in_person=False)
    action_id = await _action(db_session, u, active_event, status=status)
    await _login(client, u.email)
    r = await client.post(f"/api/participants/actions/{action_id}/respond", json={"status": "confirmed"})
    assert r.status_code == 409, r.text
    assert await _in_person(db_session, u.id) is False


async def test_open_action_still_answerable(client, db_session, active_event):
    u = await _participant(db_session, active_event, "open@example.org", in_person=False)
    action_id = await _action(db_session, u, active_event)
    await _login(client, u.email)
    r = await client.post(f"/api/participants/actions/{action_id}/respond", json={"status": "confirmed"})
    assert r.status_code == 200, r.text
    assert await _in_person(db_session, u.id) is True


async def test_portal_no_longer_offers_expired_action(client, db_session, seeded, admin_user):
    event, alice, *_ = seeded
    email = alice.email
    await EventArchiveService(db_session).archive(event.id, actor_user_id=admin_user.id)
    await _login(client, email)
    count = (await client.get("/api/participants/actions/pending-count")).json()["pending_count"]
    assert count == 1  # only the other event's action
    statuses = {a["status"] for a in (await client.get("/api/participants/actions/my-actions")).json()}
    assert "expired" in statuses


async def test_admin_stats_count_expired(client, db_session, seeded, admin_user):
    event, *_ = seeded
    event_id, admin_email = event.id, admin_user.email
    await EventArchiveService(db_session).archive(event_id, actor_user_id=admin_user.id)
    client.cookies.clear()
    r = await client.post("/api/auth/login", json={"username": admin_email, "password": "admin123"})
    client.cookies.set("session_token", r.cookies.get("session_token"))
    r = await client.get("/api/admin/actions/statistics", params={"event_id": event_id})
    assert r.status_code == 200, r.text
    assert sum(s["expired"] for s in r.json()) == 2
