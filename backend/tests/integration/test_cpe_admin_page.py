"""CPE admin page endpoints (#142): set-based eligibility, archived snapshots,
certificate list without per-row lookups, filter-independent status counts."""
from datetime import date, datetime, timedelta, timezone

import pytest

from app.models.audit_log import AuditLog
from app.models.cpe_certificate import CPECertificate
from app.models.event import Event, EventParticipation, generate_slug
from app.models.vpn import VPNCredential
from tests.personal_data_seed import make_user

pytestmark = pytest.mark.asyncio

START = date(2026, 6, 1)
END = date(2026, 6, 5)
DURING = datetime(2026, 6, 2, 12, tzinfo=timezone.utc)


async def _event(db, name="CPE Event", **kw):
    e = Event(name=name, slug=generate_slug(name), year=2026, start_date=START,
              end_date=END, is_active=kw.pop("is_active", False), **kw)
    db.add(e)
    await db.commit()
    await db.refresh(e)
    return e


async def _participant(db, event, email, *, status="confirmed", nextcloud=False,
                       powerdns=False, vpn_event_id="event", is_active=True, when=DURING):
    u = await make_user(db, email, first=email.split("@")[0], last="Tester", is_active=is_active)
    db.add(EventParticipation(user_id=u.id, event_id=event.id, status=status))
    for client_id, on in (("nextcloud", nextcloud), ("powerdns-admin", powerdns)):
        if on:
            db.add(AuditLog(user_id=u.id, action="KEYCLOAK_LOGIN",
                            details={"client_id": client_id}, created_at=when))
    # vpn_event_id: "event" (this event's pool), "legacy" (no event), an
    # event id, or None for no credential at all.
    if vpn_event_id is not None:
        db.add(VPNCredential(
            interface_ip=f"10.0.{u.id}.2", private_key="TEST-KEY", endpoint="vpn:51820",
            key_type="cyber", assigned_to_user_id=u.id,
            event_id={"event": event.id, "legacy": None}.get(vpn_event_id, vpn_event_id),
        ))
    await db.commit()
    return u


async def _elig(client, event):
    r = await client.get(f"/api/admin/cpe/eligibility/{event.id}")
    assert r.status_code == 200, r.text
    return r.json()


def _by_email(data):
    return {p["email"]: p for p in data["participants"]}


async def test_live_criteria(authenticated_admin_client, db_session):
    event = await _event(db_session)
    other = await _event(db_session, "Other Event")
    await _participant(db_session, event, "all@example.org", nextcloud=True, powerdns=True)
    await _participant(db_session, event, "nodns@example.org", nextcloud=True)
    await _participant(db_session, event, "legacyvpn@example.org", nextcloud=True,
                       powerdns=True, vpn_event_id="legacy")
    # A credential from another event's pool doesn't count (#142).
    await _participant(db_session, event, "othervpn@example.org", nextcloud=True,
                       powerdns=True, vpn_event_id=other.id)
    # Logins outside the event window don't count.
    await _participant(db_session, event, "early@example.org", nextcloud=True, powerdns=True,
                       when=datetime(2026, 5, 1, tzinfo=timezone.utc))
    await _participant(db_session, event, "invited@example.org", status="invited",
                       nextcloud=True, powerdns=True)
    await _participant(db_session, event, "inactive@example.org", is_active=False,
                       nextcloud=True, powerdns=True)

    data = await _elig(authenticated_admin_client, event)
    assert data["criteria_source"] == "live" and data["is_archived"] is False
    rows = _by_email(data)
    assert set(rows) == {"all@example.org", "nodns@example.org", "legacyvpn@example.org",
                         "othervpn@example.org", "early@example.org"}
    assert rows["all@example.org"]["eligible"] is True
    assert rows["all@example.org"]["source"] == "live"
    assert rows["nodns@example.org"]["criteria"] == {
        "has_nextcloud_login": True, "has_powerdns_login": False, "has_vpn_assigned": True}
    # Credentials without an event predate per-event pools: still accepted.
    assert rows["legacyvpn@example.org"]["eligible"] is True
    assert rows["othervpn@example.org"]["criteria"]["has_vpn_assigned"] is False
    assert rows["early@example.org"]["criteria"]["has_nextcloud_login"] is False
    assert data["eligible_count"] == 2


async def test_single_user_check_matches_bulk(authenticated_admin_client, db_session):
    event = await _event(db_session)
    other = await _event(db_session, "Other Event")
    u = await _participant(db_session, event, "othervpn@example.org", nextcloud=True,
                           powerdns=True, vpn_event_id=other.id)
    r = await authenticated_admin_client.get(f"/api/admin/cpe/eligibility/{event.id}/{u.id}")
    assert r.status_code == 200, r.text
    assert r.json()["eligible"] is False
    assert r.json()["criteria"]["has_vpn_assigned"] is False


async def test_existing_certificate_is_reported(authenticated_admin_client, db_session):
    event = await _event(db_session)
    u = await _participant(db_session, event, "certed@example.org")
    db_session.add(CPECertificate(user_id=u.id, event_id=event.id, certificate_number="CPE-T-0001",
                                  status="revoked"))
    await db_session.commit()
    row = _by_email(await _elig(authenticated_admin_client, event))["certed@example.org"]
    assert row["certificate_exists"] is True
    assert row["certificate_number"] == "CPE-T-0001"
    assert row["certificate_status"] == "revoked"


async def test_archived_event_uses_certificate_snapshot(authenticated_admin_client, db_session):
    event = await _event(db_session, is_archived=True)
    # Archive deleted the VPN credentials and the user may since be inactive;
    # the certificate's recorded criteria are what counts.
    u = await _participant(db_session, event, "snap@example.org", vpn_event_id=None,
                           is_active=False)
    await _participant(db_session, event, "nocert@example.org", nextcloud=True, powerdns=True)
    db_session.add(CPECertificate(
        user_id=u.id, event_id=event.id, certificate_number="CPE-T-0002",
        has_nextcloud_login=True, has_powerdns_login=True, has_vpn_assigned=True,
    ))
    await db_session.commit()

    data = await _elig(authenticated_admin_client, event)
    assert data["criteria_source"] == "snapshot" and data["is_archived"] is True
    rows = _by_email(data)
    snap = rows["snap@example.org"]
    assert snap["source"] == "snapshot"
    assert snap["eligible"] is True
    assert snap["criteria"] == {"has_nextcloud_login": True, "has_powerdns_login": True,
                                "has_vpn_assigned": True}
    # No certificate: nothing recorded, never recomputed from live data.
    assert rows["nocert@example.org"]["criteria"] is None
    assert rows["nocert@example.org"]["eligible"] is False


async def test_minor_needs_consent(authenticated_admin_client, db_session):
    event = await _event(db_session)
    u = await _participant(db_session, event, "minor@example.org", nextcloud=True, powerdns=True)
    u.adult_on = END + timedelta(days=365)
    await db_session.commit()
    row = _by_email(await _elig(authenticated_admin_client, event))["minor@example.org"]
    assert row["criteria"]["guardian_consent"] is False
    assert row["eligible"] is False


async def _count_queries(async_engine, coro):
    from sqlalchemy import event as sa_event
    n = {"q": 0}

    def on(*a, **k):
        n["q"] += 1
    sa_event.listen(async_engine.sync_engine, "before_cursor_execute", on)
    try:
        r = await coro()
    finally:
        sa_event.remove(async_engine.sync_engine, "before_cursor_execute", on)
    assert r.status_code == 200, r.text
    return n["q"]


async def test_eligibility_query_count_is_flat(authenticated_admin_client, db_session, async_engine):
    event = await _event(db_session)
    call = lambda: authenticated_admin_client.get(f"/api/admin/cpe/eligibility/{event.id}")  # noqa: E731
    for i in range(2):
        await _participant(db_session, event, f"few{i}@example.org", nextcloud=True)
    few = await _count_queries(async_engine, call)
    for i in range(15):
        await _participant(db_session, event, f"many{i}@example.org", powerdns=True)
    assert await _count_queries(async_engine, call) == few


async def test_certificate_list_is_flat_and_counts_ignore_filter(
    authenticated_admin_client, db_session, async_engine,
):
    event = await _event(db_session)

    async def cert(i, status="issued", pdf=True):
        u = await make_user(db_session, f"c{i}@example.org", first=f"C{i}", last="Holder")
        db_session.add(CPECertificate(
            user_id=u.id, event_id=event.id, certificate_number=f"CPE-L-{i:04d}", status=status,
            pdf_storage_key=f"cpe/{i}.pdf" if pdf else None,
        ))
        await db_session.commit()

    await cert(0)
    await cert(1, status="revoked")
    await cert(2, pdf=False)
    await cert(3, status="revoked", pdf=False)  # revoked: not "missing"

    r = await authenticated_admin_client.get(f"/api/admin/cpe/certificates/{event.id}?status=revoked")
    data = r.json()
    assert data["total"] == 2
    assert data["status_counts"] == {"issued": 2, "revoked": 2}
    assert data["missing_pdf_count"] == 1
    names = {c["first_name"] for c in data["certificates"]}
    assert names == {"C1", "C3"}

    call = lambda: authenticated_admin_client.get(f"/api/admin/cpe/certificates/{event.id}")  # noqa: E731
    few = await _count_queries(async_engine, call)
    for i in range(10, 25):
        await cert(i)
    assert await _count_queries(async_engine, call) == few
