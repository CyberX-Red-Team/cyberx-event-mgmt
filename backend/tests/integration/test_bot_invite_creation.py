"""Cipherbot creates Discord invites: pending-creation, created, and admin reset.

The bot retries POST /api/bot/invites/created with the same report until it
gets a definite answer (200, 409 or 404), possibly hours later. It deletes the
invite on 409/404 only. So:
  - a code the participation already stores is always 200;
  - 409/404 are returned only when nothing was stored;
  - 200 only after the commit.
"""
import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.audit_log import AuditLog
from app.models.event import EventParticipation
from app.models.service_api_key import ServiceAPIKey
from tests.personal_data_seed import make_user

pytestmark = pytest.mark.asyncio

CHANNEL = "1234567890"
TOKEN = "cxk_test_bot_invites"


async def _api_key(db, scopes=("bot.manage_invites",), token=TOKEN):
    db.add(ServiceAPIKey(name="cipherbot", key_hash=hashlib.sha256(token.encode()).hexdigest(),
                         key_prefix=token[:12], scopes=list(scopes), is_active=True))
    await db.commit()
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def bot(db_session):
    return await _api_key(db_session)


@pytest.fixture
async def event(db_session, active_event):
    active_event.discord_channel_id = CHANNEL
    await db_session.commit()
    return active_event


async def _participation(db, event, email, requested_at=None, **kw):
    user = await make_user(db, email)
    p = EventParticipation(user_id=user.id, event_id=event.id, status="confirmed",
                           discord_invite_requested_at=requested_at or datetime.now(timezone.utc), **kw)
    db.add(p)
    await db.commit()
    await db.refresh(p)
    return p


async def _reload(db, pid):
    db.expunge_all()
    return await db.get(EventParticipation, pid)


def _report(p, code="abc123", channel=CHANNEL):
    return {"participation_id": p.id, "invite_code": code, "channel_id": channel}


# ------------------------------------------------------------ pending-creation

async def test_pending_creation_lists_only_eligible_oldest_first(client, db_session, event, bot):
    now = datetime.now(timezone.utc)
    newer = await _participation(db_session, event, "newer@example.org", now - timedelta(minutes=1))
    older = await _participation(db_session, event, "older@example.org", now - timedelta(hours=1))
    await _participation(db_session, event, "has-code@example.org", discord_invite_code="zzz")
    await _participation(db_session, event, "suspended@example.org", suspended_at=now)
    not_requested = await _participation(db_session, event, "none@example.org")
    not_requested.discord_invite_requested_at = None
    await db_session.commit()

    resp = await client.get("/api/bot/invites/pending-creation", headers=bot)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [r["participation_id"] for r in body] == [older.id, newer.id]
    assert set(body[0]) == {"participation_id", "event_id", "event_year", "channel_id", "requested_at"}
    assert body[0]["channel_id"] == CHANNEL and body[0]["event_year"] == event.year


async def test_pending_creation_skips_archived_events_and_events_without_channel(client, db_session, event, bot):
    await _participation(db_session, event, "a@example.org")
    event.discord_channel_id = None
    await db_session.commit()
    assert (await client.get("/api/bot/invites/pending-creation", headers=bot)).json() == []
    event.discord_channel_id = CHANNEL
    event.is_archived = True
    await db_session.commit()
    assert (await client.get("/api/bot/invites/pending-creation", headers=bot)).json() == []


async def test_invite_endpoints_require_the_scope(client, db_session, event):
    headers = await _api_key(db_session, scopes=("bot.manage_roles",), token="cxk_other_scope")
    p = await _participation(db_session, event, "a@example.org")
    assert (await client.get("/api/bot/invites/pending-creation", headers=headers)).status_code == 403
    assert (await client.post("/api/bot/invites/created", json=_report(p), headers=headers)).status_code == 403
    assert (await _reload(db_session, p.id)).discord_invite_code is None


# ------------------------------------------------------------------- created

async def test_created_stores_the_code_with_audit_and_leaves_pending(client, db_session, event, bot):
    p = await _participation(db_session, event, "a@example.org", discord_invite_used_at=datetime.now(timezone.utc))

    resp = await client.post("/api/bot/invites/created", json=_report(p), headers=bot)
    assert resp.status_code == 200 and resp.json() == {"stored": True}

    p = await _reload(db_session, p.id)
    assert p.discord_invite_code == "abc123"
    assert p.discord_invite_generated_at is not None
    assert p.discord_invite_used_at is None and p.discord_invite_requested_at is None
    audit = (await db_session.execute(select(AuditLog).where(AuditLog.action == "DISCORD_INVITE_CREATED"))).scalar_one()
    assert audit.details["participation_id"] == p.id and audit.user_agent == "bot:cipherbot"
    assert (await client.get("/api/bot/invites/pending-creation", headers=bot)).json() == []


# 1a: a re-sent code the participation already stores is 200, whatever happened since.
@pytest.mark.parametrize("change", ["nothing", "suspended", "archived", "channel_changed", "re_requested"])
async def test_resending_the_stored_code_is_200_whatever_changed(client, db_session, event, bot, change):
    p = await _participation(db_session, event, "a@example.org")
    assert (await client.post("/api/bot/invites/created", json=_report(p), headers=bot)).status_code == 200
    stored = await _reload(db_session, p.id)
    generated_at = stored.discord_invite_generated_at

    if change == "suspended":
        stored.suspended_at = datetime.now(timezone.utc)
    elif change == "archived":
        event = await db_session.merge(event)
        event.is_archived = True
    elif change == "channel_changed":
        event = await db_session.merge(event)
        event.discord_channel_id = "999"
    elif change == "re_requested":
        stored.discord_invite_requested_at = datetime.now(timezone.utc)
    await db_session.commit()

    resp = await client.post("/api/bot/invites/created", json=_report(p), headers=bot)
    assert resp.status_code == 200 and resp.json() == {"stored": True}
    again = await _reload(db_session, p.id)
    assert again.discord_invite_code == "abc123"
    assert again.discord_invite_generated_at == generated_at  # the retry changes nothing
    audits = (await db_session.execute(select(AuditLog).where(AuditLog.action == "DISCORD_INVITE_CREATED"))).scalars().all()
    assert len(audits) == 1


# 1b: 409/404 only when nothing was stored.
async def test_different_code_is_409_already_has_invite_and_keeps_the_stored_one(client, db_session, event, bot):
    p = await _participation(db_session, event, "a@example.org")
    await client.post("/api/bot/invites/created", json=_report(p, "first"), headers=bot)

    resp = await client.post("/api/bot/invites/created", json=_report(p, "second"), headers=bot)
    assert resp.status_code == 409
    assert resp.json()["reason"] == "already_has_invite" and resp.json()["detail"]
    assert (await _reload(db_session, p.id)).discord_invite_code == "first"


@pytest.mark.parametrize("change", ["not_requested", "suspended", "archived", "no_channel", "channel_changed"])
async def test_ineligible_is_409_no_longer_eligible_and_nothing_stored(client, db_session, event, bot, change):
    p = await _participation(db_session, event, "a@example.org")
    channel = CHANNEL
    if change == "not_requested":
        p.discord_invite_requested_at = None
    elif change == "suspended":
        p.suspended_at = datetime.now(timezone.utc)
    elif change == "archived":
        event.is_archived = True
    elif change == "no_channel":
        event.discord_channel_id = None
    elif change == "channel_changed":
        channel = "999"
    await db_session.commit()

    resp = await client.post("/api/bot/invites/created", json=_report(p, channel=channel), headers=bot)
    assert resp.status_code == 409 and resp.json()["reason"] == "no_longer_eligible"
    p = await _reload(db_session, p.id)
    assert p.discord_invite_code is None and p.discord_invite_generated_at is None


async def test_unknown_participation_is_404(client, db_session, event, bot):
    resp = await client.post("/api/bot/invites/created",
                             json={"participation_id": 987654, "invite_code": "x", "channel_id": CHANNEL}, headers=bot)
    assert resp.status_code == 404


async def test_malformed_report_is_not_a_definite_answer(client, db_session, event, bot):
    p = await _participation(db_session, event, "a@example.org")
    resp = await client.post("/api/bot/invites/created", json={"participation_id": p.id, "invite_code": ""}, headers=bot)
    assert resp.status_code == 422  # the bot keeps the invite and retries
    assert (await _reload(db_session, p.id)).discord_invite_code is None


# 2: no 200 before the commit.
async def test_commit_failure_is_500_and_nothing_stored(client, db_session, event, bot, monkeypatch):
    p = await _participation(db_session, event, "a@example.org")
    real_commit = db_session.commit
    calls = {"n": 0}

    async def flaky_commit():
        calls["n"] += 1
        if calls["n"] == 2:  # 1st: API key last_used_at; 2nd: the invite
            raise RuntimeError("database went away")
        await real_commit()

    monkeypatch.setattr(db_session, "commit", flaky_commit)
    resp = await client.post("/api/bot/invites/created", json=_report(p), headers=bot)
    assert resp.status_code == 500  # not definite: the bot re-sends
    monkeypatch.setattr(db_session, "commit", real_commit)
    await db_session.rollback()

    p = await _reload(db_session, p.id)
    assert p.discord_invite_code is None and p.discord_invite_requested_at is not None
    assert (await db_session.execute(select(AuditLog).where(AuditLog.action == "DISCORD_INVITE_CREATED"))).first() is None

    # The re-sent report then succeeds.
    assert (await client.post("/api/bot/invites/created", json=_report(p), headers=bot)).status_code == 200
    assert (await _reload(db_session, p.id)).discord_invite_code == "abc123"


# -------------------------------------------------------------- admin reset

async def test_admin_reset_requests_a_new_invite_and_revokes_the_old(
    client, db_session, event, bot, authenticated_admin_client, monkeypatch,
):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "DISCORD_INVITE_ENABLED", True)
    p = await _participation(db_session, event, "a@example.org")
    await client.post("/api/bot/invites/created", json=_report(p, "old"), headers=bot)
    p = await _reload(db_session, p.id)
    p.discord_verified_at = datetime.now(timezone.utc)
    await db_session.commit()

    resp = await authenticated_admin_client.post(f"/api/admin/participants/{p.user_id}/regenerate-discord-invite")
    assert resp.status_code == 200, resp.text
    assert resp.json()["pending"] is True

    p = await _reload(db_session, p.id)
    assert p.discord_invite_code is None and p.discord_verified_at is None
    assert p.discord_invite_requested_at is not None and p.discord_invite_replaced_code == "old"

    pending = (await client.get("/api/bot/invites/pending-creation", headers=bot)).json()
    assert [r["participation_id"] for r in pending] == [p.id]
    revoke = (await client.get("/api/bot/invites/pending-revocation", headers=bot)).json()
    assert [(r["participation_id"], r["invite_code"]) for r in revoke] == [(p.id, "old")]

    # A late re-send of the replaced code is refused (the bot deletes it), not stored again.
    resp = await client.post("/api/bot/invites/created", json=_report(p, "old"), headers=bot)
    assert resp.status_code == 409 and resp.json()["reason"] == "no_longer_eligible"

    # The bot revokes the old code: it leaves pending-revocation, still refused afterwards.
    assert (await client.post("/api/bot/invites/old/revoked", headers=bot)).status_code == 200
    assert (await client.get("/api/bot/invites/pending-revocation", headers=bot)).json() == []
    assert (await client.post("/api/bot/invites/created", json=_report(p, "old"), headers=bot)).status_code == 409

    # The new invite is stored normally.
    assert (await client.post("/api/bot/invites/created", json=_report(p, "new"), headers=bot)).status_code == 200
    assert (await _reload(db_session, p.id)).discord_invite_code == "new"
