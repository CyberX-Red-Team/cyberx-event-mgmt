"""SendGrid batch ingest: shared scenarios + webhook route behaviour.

Scenarios live in cloudflare/packages/shared/test-vectors/ so the TypeScript
queue consumer is held to exactly the same expectations.
"""
import json
from pathlib import Path

import pytest
from sqlalchemy import func, select

from app.api.utils.validation import normalize_email
from app.models.audit_log import EmailEvent
from app.models.user import User, UserRole
from app.services import email_event_ingest
from app.services.email_event_ingest import ingest_sendgrid_events

VECTORS = Path(__file__).resolve().parents[3] / "cloudflare" / "packages" / "shared" / "test-vectors"


def _load(name):
    return json.loads((VECTORS / name).read_text())


SCENARIOS = _load("sendgrid_ingest.json")["scenarios"]


@pytest.mark.parametrize("raw,expected", _load("normalize_email.json")["cases"])
def test_normalize_email_vectors(raw, expected):
    assert normalize_email(raw) == expected


async def _make_user(db, email, status, status_ts):
    user = User(
        email=email,
        first_name="T",
        last_name="U",
        country="USA",
        role=UserRole.INVITEE.value,
        email_status=status,
        email_status_timestamp=status_ts,
    )
    db.add(user)
    return user


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s["name"] for s in SCENARIOS])
async def test_ingest_scenarios(db_session, scenario):
    for u in scenario["users"]:
        await _make_user(db_session, u["email"], u["status"], u["status_ts"])
    for event_id in scenario["existing_event_ids"]:
        db_session.add(EmailEvent(email_to="seed@example.com", event_type="seed", sendgrid_event_id=event_id))
    await db_session.commit()
    rows_before = (await db_session.execute(select(func.count(EmailEvent.id)))).scalar()

    result = await ingest_sendgrid_events(db_session, scenario["events"], now_ts=scenario["now_ts"])

    expect = scenario["expect"]
    assert (result.inserted, result.duplicates, result.skipped, result.ignored) == (
        expect["inserted"], expect["duplicates"], expect["skipped"], expect.get("ignored", 0)
    )
    rows_after = (await db_session.execute(select(func.count(EmailEvent.id)))).scalar()
    assert rows_after - rows_before == expect["inserted"]

    db_session.expire_all()
    for email, state in expect["users"].items():
        user = (await db_session.execute(select(User).where(User.email == email))).scalar_one()
        assert user.email_status == state["status"]
        assert (user.email_status_timestamp or 0) == state["status_ts"]


async def test_events_link_to_user(db_session):
    user = await _make_user(db_session, "link@example.com", "GOOD", None)
    await db_session.commit()
    await ingest_sendgrid_events(
        db_session, [{"email": "LINK@example.com", "event": "deferred", "sg_event_id": "l1"}]
    )
    event = (await db_session.execute(select(EmailEvent).where(EmailEvent.sendgrid_event_id == "l1"))).scalar_one()
    assert event.user_id == user.id
    assert event.payload["event"] == "deferred"


async def test_batch_is_all_or_nothing(db_session, monkeypatch):
    """A failure after the insert rolls back every event in the batch."""
    await _make_user(db_session, "aon@example.com", "GOOD", 0)
    await db_session.commit()

    def boom(*args, **kwargs):
        raise RuntimeError("simulated failure during status planning")

    monkeypatch.setattr(email_event_ingest, "plan_status_updates", boom)
    events = [
        {"email": "aon@example.com", "event": "bounce", "sg_event_id": "x1", "timestamp": 1},
        {"email": "aon@example.com", "event": "deferred", "sg_event_id": "x2", "timestamp": 2},
    ]
    with pytest.raises(RuntimeError):
        await ingest_sendgrid_events(db_session, events)

    count = (await db_session.execute(
        select(func.count(EmailEvent.id)).where(EmailEvent.sendgrid_event_id.in_(["x1", "x2"]))
    )).scalar()
    assert count == 0


# ---------------------------------------------------------------- route

SENDGRID_URL = "/api/webhooks/sendgrid"


async def test_route_stores_batch_and_is_idempotent(client, db_session):
    await _make_user(db_session, "route@example.com", "UNKNOWN", None)
    await db_session.commit()
    batch = [
        {"email": "route@example.com", "event": "delivered", "sg_event_id": "r1", "timestamp": 10},
        {"email": "route@example.com", "event": "deferred", "sg_event_id": "r2", "timestamp": 11},
    ]
    first = await client.post(SENDGRID_URL, json=batch)
    assert first.status_code == 200
    assert first.json()["inserted"] == 2

    retry = await client.post(SENDGRID_URL, json=batch)
    assert retry.status_code == 200
    assert retry.json()["inserted"] == 0
    assert retry.json()["duplicates"] == 2

    count = (await db_session.execute(
        select(func.count(EmailEvent.id)).where(EmailEvent.sendgrid_event_id.in_(["r1", "r2"]))
    )).scalar()
    assert count == 2


async def test_route_drops_open_and_click_events(client, db_session):
    """The Privacy Policy says we don't track opens or clicks: never stored."""
    batch = [
        {"email": "eng@example.com", "event": "open", "sg_event_id": "o1", "timestamp": 10},
        {"email": "eng@example.com", "event": "click", "sg_event_id": "c1", "timestamp": 11, "url": "https://x"},
    ]
    resp = await client.post(SENDGRID_URL, json=batch)
    assert resp.status_code == 200
    assert (resp.json()["inserted"], resp.json()["ignored"], resp.json()["skipped"]) == (0, 2, 0)
    count = (await db_session.execute(
        select(func.count(EmailEvent.id)).where(EmailEvent.sendgrid_event_id.in_(["o1", "c1"]))
    )).scalar()
    assert count == 0


async def test_route_returns_500_on_processing_error(client, monkeypatch):
    """SendGrid retries only on non-2xx; the old handler returned 200 here."""
    from app.api.routes import webhooks

    async def fail(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(webhooks, "ingest_sendgrid_events", fail)
    resp = await client.post(SENDGRID_URL, json=[{"email": "a@example.com", "event": "open"}])
    assert resp.status_code == 500


async def test_route_rejects_invalid_json(client):
    resp = await client.post(SENDGRID_URL, content=b"{not json", headers={"Content-Type": "application/json"})
    assert resp.status_code == 400


async def test_route_wraps_single_object(client):
    resp = await client.post(SENDGRID_URL, json={"email": "solo@example.com", "event": "processed"})
    assert resp.status_code == 200
    assert resp.json()["total"] == 1


async def test_route_verifies_signature_when_key_configured(client, monkeypatch):
    from app.api.routes import webhooks

    sig = _load("webhook_signatures.json")["sendgrid"]
    monkeypatch.setattr(webhooks.settings, "SENDGRID_WEBHOOK_VERIFICATION_KEY", sig["public_key"])
    # Vector timestamps are fixed; bypass freshness to test the signature alone.
    monkeypatch.setattr(webhooks, "verify_timestamp_freshness", lambda *a, **k: True)

    good = sig["cases"][0]
    ok = await client.post(SENDGRID_URL, content=good["body"].encode(), headers={
        "Content-Type": "application/json",
        "X-Twilio-Email-Event-Webhook-Signature": good["signature"],
        "X-Twilio-Email-Event-Webhook-Timestamp": good["timestamp"],
    })
    assert ok.status_code == 200

    bad = sig["cases"][2]  # body altered
    rejected = await client.post(SENDGRID_URL, content=bad["body"].encode(), headers={
        "Content-Type": "application/json",
        "X-Twilio-Email-Event-Webhook-Signature": bad["signature"],
        "X-Twilio-Email-Event-Webhook-Timestamp": bad["timestamp"],
    })
    assert rejected.status_code == 401


@pytest.mark.parametrize("case", _load("webhook_signatures.json")["sendgrid"]["cases"])
def test_sendgrid_signature_vectors(case):
    from app.utils.webhook_security import verify_sendgrid_signature

    key = _load("webhook_signatures.json")["sendgrid"]["public_key"]
    assert verify_sendgrid_signature(
        case["body"].encode(), case["signature"], case["timestamp"], key
    ) is case["valid"]
