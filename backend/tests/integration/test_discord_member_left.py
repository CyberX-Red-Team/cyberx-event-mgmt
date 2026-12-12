"""Members who leave the Discord server (#175).

- POST /api/bot/member-left records the leave (and reason) on the linked user;
  POST /api/bot/member-joined clears it. Unlinked IDs get recorded=false.
  Both are idempotent and audited (user ID and reason only). /verify and an
  admin invite reset clear it too.
- The participant's active-event data says they left; POST
  /api/events/active/discord-rejoin requests a fresh invite through the usual
  flow, keeps the link (and the verified mark), and queues the used invite
  for revocation. Banned members can't.
"""
import hashlib
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.models.audit_log import AuditLog
from app.models.event import EventParticipation
from app.models.service_api_key import ServiceAPIKey
from app.models.user import User

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

CHANNEL = "1234567890"
TOKEN = "cxk_test_bot_members"
SNOWFLAKE = "300000000000000175"


@pytest.fixture
async def bot(db_session):
    db_session.add(ServiceAPIKey(name="cipherbot", key_hash=hashlib.sha256(TOKEN.encode()).hexdigest(),
                                 key_prefix=TOKEN[:12], scopes=["bot.update", "bot.manage_invites"],
                                 is_active=True))
    await db_session.commit()
    return {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def _invites_on(monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "DISCORD_INVITE_ENABLED", True)


@pytest.fixture
async def linked(db_session, active_event, invitee_user):
    """The invitee, linked and verified for the active event, invite used."""
    active_event.discord_channel_id = CHANNEL
    invitee_user.snowflake_id = SNOWFLAKE
    invitee_user.discord_username = "player175"
    now = datetime.now(timezone.utc)
    p = EventParticipation(user_id=invitee_user.id, event_id=active_event.id, status="confirmed",
                           discord_invite_code="used175", discord_invite_generated_at=now,
                           discord_invite_used_at=now, discord_verified_at=now)
    db_session.add(p)
    await db_session.commit()
    return invitee_user.id, p.id


async def _user(db, uid):
    db.expire_all()
    return (await db.execute(select(User).where(User.id == uid))).scalar_one()


async def _part(db, pid):
    db.expire_all()
    return (await db.execute(select(EventParticipation).where(EventParticipation.id == pid))).scalar_one()


async def _left(client, bot, reason="left", discord_id=SNOWFLAKE):
    return await client.post("/api/bot/member-left", json={"discord_id": discord_id, "reason": reason},
                             headers=bot)


# ─── bot endpoints ───────────────────────────────────────────────────

async def test_left_then_joined_round_trip(client, db_session, bot, linked):
    uid, _ = linked
    r = await _left(client, bot, "kicked")
    assert r.status_code == 200, r.text
    assert r.json() == {"recorded": True}
    u = await _user(db_session, uid)
    assert u.discord_left_at is not None and u.discord_left_reason == "kicked"
    assert u.snowflake_id == SNOWFLAKE  # the link is kept

    r = await client.post("/api/bot/member-joined", json={"discord_id": SNOWFLAKE}, headers=bot)
    assert r.status_code == 200 and r.json() == {"recorded": True}
    u = await _user(db_session, uid)
    assert u.discord_left_at is None and u.discord_left_reason is None

    audit = (await db_session.execute(select(AuditLog.action, AuditLog.details).where(
        AuditLog.action.in_(["DISCORD_MEMBER_LEFT", "DISCORD_MEMBER_REJOINED"])).order_by(AuditLog.id))).all()
    assert [a for a, _ in audit] == ["DISCORD_MEMBER_LEFT", "DISCORD_MEMBER_REJOINED"]
    assert audit[0][1] == {"user_id": uid, "reason": "kicked"}


async def test_repeat_leave_is_idempotent_and_updates_reason(client, db_session, bot, linked):
    uid, _ = linked
    await _left(client, bot, "left")
    first = (await _user(db_session, uid)).discord_left_at
    await _left(client, bot, "left")
    await _left(client, bot, "banned")
    u = await _user(db_session, uid)
    assert u.discord_left_at == first and u.discord_left_reason == "banned"
    n = len((await db_session.execute(select(AuditLog).where(AuditLog.action == "DISCORD_MEMBER_LEFT"))).all())
    assert n == 2  # left, then banned; the repeat changed nothing


async def test_unlinked_id_is_not_recorded(client, db_session, bot, linked):
    r = await _left(client, bot, discord_id="999999999999999999")
    assert r.status_code == 200 and r.json() == {"recorded": False}
    r = await client.post("/api/bot/member-joined", json={"discord_id": "999999999999999999"}, headers=bot)
    assert r.json() == {"recorded": False}


async def test_bad_reason_is_422_and_scope_needed(client, db_session, bot, linked):
    assert (await _left(client, bot, "exploded")).status_code == 422
    token = "cxk_test_lookup_175"
    db_session.add(ServiceAPIKey(name="lookup", key_hash=hashlib.sha256(token.encode()).hexdigest(),
                                 key_prefix=token[:12], scopes=["bot.lookup"], is_active=True))
    await db_session.commit()
    r = await _left(client, {"Authorization": f"Bearer {token}"})
    assert r.status_code == 403


async def test_verify_clears_a_leave(client, db_session, bot, linked):
    uid, pid = linked
    await _left(client, bot)
    p = await _part(db_session, pid)
    p.discord_invite_code, p.discord_invite_used_at = "fresh175", None
    await db_session.commit()
    token = "cxk_test_verify_175"
    db_session.add(ServiceAPIKey(name="verify", key_hash=hashlib.sha256(token.encode()).hexdigest(),
                                 key_prefix=token[:12], scopes=["bot.verify"], is_active=True))
    await db_session.commit()

    r = await client.post("/api/bot/verify", json={"invite_code": "fresh175", "discord_id": SNOWFLAKE},
                          headers={"Authorization": f"Bearer {token}"})

    assert r.status_code == 200, r.text
    assert (await _user(db_session, uid)).discord_left_at is None


async def test_admin_reset_clears_a_leave(client, db_session, bot, linked, authenticated_admin_client):
    uid, _ = linked
    await _left(client, bot)
    r = await authenticated_admin_client.post(f"/api/admin/participants/{uid}/regenerate-discord-invite")
    assert r.status_code == 200, r.text
    u = await _user(db_session, uid)
    assert u.snowflake_id is None and u.discord_left_at is None and u.discord_left_reason is None


async def test_admin_user_list_shows_leave(client, db_session, bot, linked, authenticated_admin_client):
    uid, _ = linked
    await _left(client, bot, "pruned")
    r = await authenticated_admin_client.get(f"/api/admin/participants/{uid}")
    assert r.status_code == 200, r.text
    assert r.json()["discord_left_reason"] == "pruned" and r.json()["discord_left_at"]


# ─── participant portal ──────────────────────────────────────────────

async def test_participant_sees_leave_and_rejoins(client, db_session, bot, linked, invitee_session_token):
    uid, pid = linked
    await _left(client, bot)
    client.cookies.set("session_token", invitee_session_token)

    part = (await client.get("/api/events/active")).json()["participation"]
    assert part["discord_left"] is True and part["discord_can_rejoin"] is True
    assert part["discord_left_reason"] == "left" and part["discord_invite_link"] is None

    r = await client.post("/api/events/active/discord-rejoin")
    assert r.status_code == 200, r.text
    p = await _part(db_session, pid)
    assert p.discord_invite_code is None and p.discord_invite_used_at is None
    assert p.discord_invite_requested_at is not None
    assert p.discord_invite_replaced_code == "used175"   # queued for revocation
    assert p.discord_verified_at is not None             # still verified: roles come back
    u = await _user(db_session, uid)
    assert u.snowflake_id == SNOWFLAKE                    # still linked

    part = (await client.get("/api/events/active")).json()["participation"]
    assert part["discord_invite_pending"] is True and part["discord_can_rejoin"] is False
    assert (await client.post("/api/events/active/discord-rejoin")).status_code == 409  # already asked

    # The bot makes the invite through the usual flow; the portal shows the link.
    pending = (await client.get("/api/bot/invites/pending-creation", headers=bot)).json()
    assert [x["participation_id"] for x in pending] == [pid]
    r = await client.post("/api/bot/invites/created", headers=bot,
                          json={"participation_id": pid, "invite_code": "back175", "channel_id": CHANNEL})
    assert r.status_code == 200, r.text
    part = (await client.get("/api/events/active")).json()["participation"]
    assert part["discord_invite_link"] == "https://discord.gg/back175"
    assert part["discord_left"] is True

    # They rejoin: the bot reports it, and the portal shows "linked" again.
    await client.post("/api/bot/member-joined", json={"discord_id": SNOWFLAKE}, headers=bot)
    part = (await client.get("/api/events/active")).json()["participation"]
    assert part["discord_left"] is False and part["discord_verified"] is True


async def test_banned_member_cannot_rejoin(client, db_session, bot, linked, invitee_session_token):
    await _left(client, bot, "banned")
    client.cookies.set("session_token", invitee_session_token)
    part = (await client.get("/api/events/active")).json()["participation"]
    assert part["discord_left"] is True and part["discord_can_rejoin"] is False
    assert (await client.post("/api/events/active/discord-rejoin")).status_code == 409


async def test_rejoin_needs_a_leave(client, db_session, bot, linked, invitee_session_token):
    client.cookies.set("session_token", invitee_session_token)
    part = (await client.get("/api/events/active")).json()["participation"]
    assert part["discord_left"] is False and part["discord_can_rejoin"] is False
    assert (await client.post("/api/events/active/discord-rejoin")).status_code == 409
