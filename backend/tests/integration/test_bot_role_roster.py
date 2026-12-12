"""Platform-managed Discord roles as user labels (#52).

A DiscordRole is a label, separate from platform permission roles. Users hold
it by rule (active-event status, verified, platform role) and/or by hand
assignment (per event for event-scoped labels, until removed for persistent
ones), and can hold several. GET /api/bot/role-roster tells the bot which
Discord role IDs each linked, active user should hold.

Also: deactivated users drop off the verified roster, and the legacy role
endpoint keeps role_id in step with the role column.
"""
import hashlib
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.models.audit_log import AuditLog
from app.models.discord_role import DiscordRole, DiscordRoleAssignment
from app.models.event import Event, EventParticipation
from app.models.role import Role
from app.models.service_api_key import ServiceAPIKey
from app.models.user import User
from tests.personal_data_seed import make_user

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

TOKEN = "cxk_test_bot_roles"
RED, DEV, PINK, STAFF = "900000000000000001", "900000000000000002", "900000000000000003", "900000000000000004"


async def _api_key(db, scopes=("bot.manage_roles",), token=TOKEN):
    db.add(ServiceAPIKey(name="cipherbot", key_hash=hashlib.sha256(token.encode()).hexdigest(),
                         key_prefix=token[:12], scopes=list(scopes), is_active=True))
    await db.commit()
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def bot(db_session):
    return await _api_key(db_session)


@pytest.fixture
async def roles(db_session, admin_role, sponsor_role, invitee_role):
    staff = Role(name="Event Staff", slug="event-staff", base_type="sponsor",
                 permissions=list(sponsor_role.permissions), is_system=False)
    db_session.add(staff)
    await db_session.commit()
    return {"admin": admin_role, "sponsor": sponsor_role, "invitee": invitee_role, "staff": staff}


_snowflake = iter(range(100000000000000001, 100000000000999999))


async def _linked(db, email, role, **kw):
    return await make_user(db, email, role=role.base_type, role_id=role.id,
                           snowflake_id=str(next(_snowflake)), **kw)


async def _participate(db, user, event, status="confirmed", verified=False):
    db.add(EventParticipation(user_id=user.id, event_id=event.id, status=status,
                              discord_verified_at=datetime.now(timezone.utc) if verified else None))
    await db.commit()


async def _label(db, name, snowflake, scope="event", rule=None, is_active=True):
    r = DiscordRole(name=name, discord_role_id=snowflake, scope=scope, rule=rule, is_active=is_active)
    db.add(r)
    await db.commit()
    return r


async def _assign(db, label, user, event=None):
    db.add(DiscordRoleAssignment(discord_role_id=label.id, user_id=user.id,
                                 event_id=event.id if event else None))
    await db.commit()


async def _roster(client, headers):
    resp = await client.get("/api/bot/role-roster", headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return body, {m["discord_id"]: m["role_ids"] for m in body["members"]}


# ─── roster ──────────────────────────────────────────────────────────

async def test_base_rule_plus_event_specialties(client, db_session, bot, roles, active_event):
    red = await _label(db_session, "Red Team", RED, rule={"event_statuses": ["confirmed"],
                                                         "platform_role_ids": [roles["invitee"].id]})
    dev = await _label(db_session, "Developer", DEV)
    pink = await _label(db_session, "Pink", PINK)
    alice = await _linked(db_session, "alice.r@example.org", roles["invitee"])
    bob = await _linked(db_session, "bob.r@example.org", roles["invitee"])
    carol = await _linked(db_session, "carol.r@example.org", roles["invitee"])
    for u in (alice, bob):
        await _participate(db_session, u, active_event, "confirmed")
    await _participate(db_session, carol, active_event, "declined")
    await _assign(db_session, dev, alice, active_event)
    await _assign(db_session, pink, alice, active_event)
    await _assign(db_session, pink, carol, active_event)  # declined, but tagged by hand

    body, by_id = await _roster(client, bot)

    assert body["managed_role_ids"] == sorted([RED, DEV, PINK])
    assert by_id[alice.snowflake_id] == sorted([RED, DEV, PINK])
    assert by_id[bob.snowflake_id] == [RED]
    assert by_id[carol.snowflake_id] == [PINK]
    assert body["count"] == 3
    assert red.id and dev.id


async def test_verified_and_platform_role_rules(client, db_session, bot, roles, active_event):
    await _label(db_session, "Verified", RED, rule={"verified": True})
    await _label(db_session, "Staff", STAFF, scope="persistent",
                 rule={"platform_role_ids": [roles["staff"].id]})
    v = await _linked(db_session, "verified.r@example.org", roles["invitee"])
    c = await _linked(db_session, "confirmedonly.r@example.org", roles["invitee"])
    s = await _linked(db_session, "staff.r@example.org", roles["staff"])
    await _participate(db_session, v, active_event, "confirmed", verified=True)
    await _participate(db_session, c, active_event, "confirmed")

    _, by_id = await _roster(client, bot)

    assert by_id[v.snowflake_id] == [RED]
    assert c.snowflake_id not in by_id
    assert by_id[s.snowflake_id] == [STAFF]


async def test_between_seasons_only_persistent_labels(client, db_session, bot, roles, active_event):
    red = await _label(db_session, "Red Team", RED, rule={"event_statuses": ["confirmed"]})
    dev = await _label(db_session, "Developer", DEV)
    lead = await _label(db_session, "Lead", STAFF, scope="persistent")
    u = await _linked(db_session, "season.r@example.org", roles["invitee"])
    await _participate(db_session, u, active_event, "confirmed")
    await _assign(db_session, dev, u, active_event)
    await _assign(db_session, lead, u)
    active_event.is_active = False
    await db_session.commit()

    body, by_id = await _roster(client, bot)

    assert body["active_event"] is None
    assert by_id[u.snowflake_id] == [STAFF]
    # Still managed, so the bot strips them from everyone.
    assert {RED, DEV} <= set(body["managed_role_ids"])
    assert red.id


async def test_event_assignment_does_not_carry_to_next_event(client, db_session, bot, roles, active_event):
    dev = await _label(db_session, "Developer", DEV)
    u = await _linked(db_session, "carry.r@example.org", roles["invitee"])
    await _assign(db_session, dev, u, active_event)
    active_event.is_active = False
    nxt = Event(name="Next", slug="next-2027", year=2027, is_active=True)
    db_session.add(nxt)
    await db_session.commit()

    _, by_id = await _roster(client, bot)

    assert u.snowflake_id not in by_id


async def test_inactive_label_unmanaged_and_users_filtered(client, db_session, bot, roles, active_event):
    await _label(db_session, "Old", PINK, scope="persistent", is_active=False)
    lead = await _label(db_session, "Lead", STAFF, scope="persistent")
    linked = await _linked(db_session, "linked.r@example.org", roles["invitee"])
    unlinked = await make_user(db_session, "unlinked.r@example.org", role_id=roles["invitee"].id)
    gone = await _linked(db_session, "gone.r@example.org", roles["invitee"], is_active=False)
    for u in (linked, unlinked, gone):
        await _assign(db_session, lead, u)
    await _participate(db_session, gone, active_event, "confirmed", verified=True)

    body, by_id = await _roster(client, bot)

    assert body["managed_role_ids"] == [STAFF]
    assert by_id == {linked.snowflake_id: [STAFF]}
    verified = (await client.get("/api/bot/verified-roster", headers=bot)).json()
    assert gone.snowflake_id not in verified["verified_discord_ids"]


async def test_legacy_user_without_role_id_matches_system_role(client, db_session, bot, roles):
    await _label(db_session, "Sponsors", STAFF, scope="persistent",
                 rule={"platform_role_ids": [roles["sponsor"].id]})
    u = await make_user(db_session, "legacy.r@example.org", role="sponsor", snowflake_id="200000000000000001")
    _, by_id = await _roster(client, bot)
    assert by_id[u.snowflake_id] == [STAFF]


async def test_wrong_scope_is_403(client, db_session, roles):
    headers = await _api_key(db_session, scopes=("bot.lookup",), token="cxk_test_lookup_only")
    assert (await client.get("/api/bot/role-roster", headers=headers)).status_code == 403


async def test_roster_query_count_is_flat(client, db_session, bot, roles, active_event, async_engine):
    from sqlalchemy import event as sa_event
    await _label(db_session, "Red Team", RED, rule={"event_statuses": ["confirmed"]})
    await _label(db_session, "Dev", DEV)

    async def count_queries():
        n = {"q": 0}

        def on(*a, **k):
            n["q"] += 1
        sa_event.listen(async_engine.sync_engine, "before_cursor_execute", on)
        try:
            await _roster(client, bot)
        finally:
            sa_event.remove(async_engine.sync_engine, "before_cursor_execute", on)
        return n["q"]

    for i in range(3):
        u = await _linked(db_session, f"few{i}.r@example.org", roles["invitee"])
        await _participate(db_session, u, active_event)
    few = await count_queries()
    assert few > 0
    for i in range(20):
        u = await _linked(db_session, f"many{i}.r@example.org", roles["invitee"])
        await _participate(db_session, u, active_event)
    assert await count_queries() == few


# ─── admin API ───────────────────────────────────────────────────────

async def test_admin_create_tag_untag_and_audit(authenticated_admin_client, db_session, bot, roles, active_event):
    c = authenticated_admin_client
    u1 = await _linked(db_session, "tag1.r@example.org", roles["invitee"])
    u2 = await _linked(db_session, "tag2.r@example.org", roles["invitee"])

    resp = await c.post("/api/admin/discord-roles", json={"name": "Developer", "discord_role_id": DEV})
    assert resp.status_code == 201, resp.text
    rid = resp.json()["id"]

    resp = await c.post(f"/api/admin/discord-roles/{rid}/assign",
                        json={"user_ids": [u1.id], "emails": ["TAG2.r@example.org", "nobody@example.org"]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["added"] == sorted([u1.id, u2.id])
    assert body["not_found_emails"] == ["nobody@example.org"]
    again = (await c.post(f"/api/admin/discord-roles/{rid}/assign", json={"user_ids": [u1.id]})).json()
    assert again["added"] == [] and again["already_assigned"] == [u1.id]

    labels = (await c.get(f"/api/admin/discord-roles/by-user?user_ids={u1.id},{u2.id}")).json()["labels"]
    assert labels[str(u1.id)] == [{"id": rid, "name": "Developer", "color": None, "scope": "event",
                                   "by_rule": False, "manual": True}]

    resp = await c.post(f"/api/admin/discord-roles/{rid}/unassign", json={"user_ids": [u2.id]})
    assert resp.json()["removed"] == [u2.id]
    _, by_id = await _roster(c, bot)
    assert by_id == {u1.snowflake_id: [DEV]}

    actions = (await db_session.execute(
        select(AuditLog.action).where(AuditLog.resource_type == "DISCORD_ROLE").order_by(AuditLog.id)
    )).scalars().all()
    assert actions == ["DISCORD_ROLE_CREATE", "DISCORD_ROLE_ASSIGN", "DISCORD_ROLE_UNASSIGN"]
    stored = (await db_session.execute(select(DiscordRoleAssignment))).scalars().all()
    assert [(a.user_id, a.event_id) for a in stored] == [(u1.id, active_event.id)]


async def test_admin_validation(authenticated_admin_client, db_session, roles):
    c = authenticated_admin_client
    assert (await c.post("/api/admin/discord-roles",
                         json={"name": "X", "discord_role_id": "not-a-number"})).status_code == 422
    assert (await c.post("/api/admin/discord-roles", json={
        "name": "X", "discord_role_id": RED, "rule": {"event_statuses": ["maybe"]}})).status_code == 422
    assert (await c.post("/api/admin/discord-roles", json={
        "name": "X", "discord_role_id": RED, "rule": {"platform_role_ids": [99999]}})).status_code == 422
    ok = await c.post("/api/admin/discord-roles", json={
        "name": "Red", "discord_role_id": RED, "rule": {"event_statuses": ["confirmed"], "verified": False}})
    assert ok.status_code == 201
    assert ok.json()["rule"] == {"event_statuses": ["confirmed"]}
    assert (await c.post("/api/admin/discord-roles",
                         json={"name": "Dup", "discord_role_id": RED})).status_code == 409


async def test_event_label_needs_active_event(authenticated_admin_client, db_session, roles, invitee_user):
    c = authenticated_admin_client
    rid = (await c.post("/api/admin/discord-roles", json={"name": "Dev", "discord_role_id": DEV})).json()["id"]
    resp = await c.post(f"/api/admin/discord-roles/{rid}/assign", json={"user_ids": [invitee_user.id]})
    assert resp.status_code == 409


async def test_scope_change_blocked_while_assigned(authenticated_admin_client, db_session, roles, invitee_user):
    c = authenticated_admin_client
    rid = (await c.post("/api/admin/discord-roles", json={
        "name": "Lead", "discord_role_id": STAFF, "scope": "persistent"})).json()["id"]
    await c.post(f"/api/admin/discord-roles/{rid}/assign", json={"user_ids": [invitee_user.id]})
    assert (await c.put(f"/api/admin/discord-roles/{rid}", json={"scope": "event"})).status_code == 409


async def test_non_admin_forbidden(authenticated_sponsor_client, roles):
    assert (await authenticated_sponsor_client.get("/api/admin/discord-roles")).status_code == 403


# ─── role drift: legacy endpoint keeps role_id in step ───────────────

async def _role_change(client, participant_id, role):
    return await client.put(f"/api/admin/participants/{participant_id}/role",
                            json={"participant_id": participant_id, "role": role})


async def test_legacy_role_change_moves_role_id(authenticated_admin_client, db_session, roles):
    u = await _linked(db_session, "promote.r@example.org", roles["invitee"],
                      permission_overrides={"vpn.request": False})

    resp = await _role_change(authenticated_admin_client, u.id, "sponsor")

    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    fresh = (await db_session.execute(select(User).where(User.id == u.id))).scalar_one()
    assert fresh.role == "sponsor"
    assert fresh.role_id == roles["sponsor"].id
    assert fresh.permission_overrides == {}


async def test_legacy_role_change_keeps_custom_role_of_same_base_type(
    authenticated_admin_client, db_session, roles
):
    u = await _linked(db_session, "staff3.r@example.org", roles["staff"])

    resp = await _role_change(authenticated_admin_client, u.id, "sponsor")

    assert resp.status_code == 200, resp.text
    db_session.expire_all()
    fresh = (await db_session.execute(select(User).where(User.id == u.id))).scalar_one()
    assert fresh.role_id == roles["staff"].id


# ─── any-event status rule (#170) ────────────────────────────────────

async def _past_event(db, name, year):
    from tests.personal_data_seed import make_event
    return await make_event(db, name, year=year, is_active=False, is_archived=True)


async def test_any_event_status_matches_past_events_between_seasons(client, db_session, bot, roles, active_event):
    member = await _label(db_session, "Member", RED, rule={"any_event_statuses": ["confirmed"]})
    past = await _past_event(db_session, "Past Season", 2024)
    alumni = await _linked(db_session, "alumni.r@example.org", roles["invitee"])
    declined = await _linked(db_session, "declined.r@example.org", roles["invitee"])
    first_timer = await _linked(db_session, "first.r@example.org", roles["invitee"])
    never = await _linked(db_session, "never.r@example.org", roles["invitee"])
    gone = await _linked(db_session, "gone2.r@example.org", roles["invitee"], is_active=False)
    await _participate(db_session, alumni, past, "confirmed")
    await _participate(db_session, alumni, active_event, "invited")  # not yet confirmed this year
    await _participate(db_session, declined, past, "declined")
    await _participate(db_session, first_timer, active_event, "confirmed")
    await _participate(db_session, gone, past, "confirmed")

    _, by_id = await _roster(client, bot)
    assert by_id.get(alumni.snowflake_id) == [RED]
    assert by_id.get(first_timer.snowflake_id) == [RED]  # the current event counts too
    assert declined.snowflake_id not in by_id
    assert never.snowflake_id not in by_id
    assert gone.snowflake_id not in by_id  # deactivated users hold nothing

    # Between seasons the role stays, unlike an active-event status rule. (The
    # request above detached active_event from the test session: use UPDATE.)
    from sqlalchemy import update
    await db_session.execute(update(Event).where(Event.id == active_event.id).values(is_active=False))
    await db_session.commit()
    body, by_id = await _roster(client, bot)
    assert body["active_event"] is None
    assert by_id.get(alumni.snowflake_id) == [RED]
    assert by_id.get(first_timer.snowflake_id) == [RED]
    assert member.id


async def test_any_event_status_combines_with_other_fields(client, db_session, bot, roles, active_event):
    await _label(db_session, "Sponsor alumni", STAFF,
                 rule={"any_event_statuses": ["confirmed"], "platform_role_ids": [roles["sponsor"].id]})
    await _label(db_session, "Back again", DEV,
                 rule={"any_event_statuses": ["confirmed"], "event_statuses": ["confirmed"]})
    past = await _past_event(db_session, "Older Season", 2023)
    sponsor = await _linked(db_session, "sp.r@example.org", roles["sponsor"])
    invitee = await _linked(db_session, "inv.r@example.org", roles["invitee"])
    new_sponsor = await _linked(db_session, "newsp.r@example.org", roles["sponsor"])
    newcomer = await _linked(db_session, "newinv.r@example.org", roles["invitee"])
    for u in (sponsor, invitee):
        await _participate(db_session, u, past, "confirmed")
    await _participate(db_session, invitee, active_event, "confirmed")
    await _participate(db_session, new_sponsor, past, "declined")

    _, by_id = await _roster(client, bot)

    assert by_id.get(sponsor.snowflake_id) == [STAFF]  # not confirmed this year: no DEV
    assert by_id.get(invitee.snowflake_id) == [DEV]    # not a sponsor: no STAFF
    assert new_sponsor.snowflake_id not in by_id       # a sponsor, but never confirmed
    assert newcomer.snowflake_id not in by_id


async def test_any_event_query_count_is_flat(client, db_session, bot, roles, active_event, async_engine):
    from sqlalchemy import event as sa_event
    await _label(db_session, "Member", RED, rule={"any_event_statuses": ["confirmed"]})
    past = await _past_event(db_session, "Flat Season", 2022)

    async def count_queries():
        n = {"q": 0}

        def on(*a, **k):
            n["q"] += 1
        sa_event.listen(async_engine.sync_engine, "before_cursor_execute", on)
        try:
            await _roster(client, bot)
        finally:
            sa_event.remove(async_engine.sync_engine, "before_cursor_execute", on)
        return n["q"]

    for i in range(3):
        u = await _linked(db_session, f"afew{i}.r@example.org", roles["invitee"])
        await _participate(db_session, u, past)
    few = await count_queries()
    for i in range(20):
        u = await _linked(db_session, f"amany{i}.r@example.org", roles["invitee"])
        await _participate(db_session, u, past)
        await _participate(db_session, u, active_event)
    assert await count_queries() == few


async def test_any_event_rule_validation(authenticated_admin_client, db_session, roles):
    c = authenticated_admin_client
    assert (await c.post("/api/admin/discord-roles", json={
        "name": "X", "discord_role_id": RED, "rule": {"any_event_statuses": ["maybe"]}})).status_code == 422
    ok = await c.post("/api/admin/discord-roles", json={
        "name": "Member", "discord_role_id": RED,
        "rule": {"any_event_statuses": ["confirmed", "confirmed"], "event_statuses": []}})
    assert ok.status_code == 201, ok.text
    assert ok.json()["rule"] == {"any_event_statuses": ["confirmed"]}
