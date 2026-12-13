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


# ─── label conditions (#179) ─────────────────────────────────────────

HACKER, TEAMX, ALT = "900000000000000011", "900000000000000012", "900000000000000013"


async def test_exclude_drops_rule_matches_but_not_hand_assignments(client, db_session, bot, roles, active_event):
    dev = await _label(db_session, "Developer", DEV, scope="persistent")
    hacker = await _label(db_session, "Hacker", HACKER, rule={"event_statuses": ["confirmed"],
                                                               "exclude_label_ids": [dev.id]})
    op = await _linked(db_session, "op.c@example.org", roles["invitee"])
    coder = await _linked(db_session, "coder.c@example.org", roles["invitee"])
    tagged = await _linked(db_session, "tagged.c@example.org", roles["invitee"])
    for u in (op, coder, tagged):
        await _participate(db_session, u, active_event)
    await _assign(db_session, dev, coder)
    await _assign(db_session, dev, tagged)
    await _assign(db_session, hacker, tagged, active_event)  # by hand: wins over the exclusion

    _, by_id = await _roster(client, bot)

    assert by_id[op.snowflake_id] == [HACKER]
    assert by_id[coder.snowflake_id] == [DEV]
    assert by_id[tagged.snowflake_id] == sorted([DEV, HACKER])


async def test_require_needs_any_one_of_the_labels(client, db_session, bot, roles, active_event):
    a = await _label(db_session, "A", RED, scope="persistent")
    b = await _label(db_session, "B", PINK, scope="persistent")
    sub = await _label(db_session, "Sub", TEAMX, rule={"require_label_ids": [a.id, b.id]})
    ua = await _linked(db_session, "ua.c@example.org", roles["invitee"])
    ub = await _linked(db_session, "ub.c@example.org", roles["invitee"])
    none = await _linked(db_session, "none.c@example.org", roles["invitee"])
    await _assign(db_session, a, ua)
    await _assign(db_session, b, ub)
    await _participate(db_session, none, active_event)

    _, by_id = await _roster(client, bot)

    assert by_id[ua.snowflake_id] == sorted([RED, TEAMX])
    assert by_id[ub.snowflake_id] == sorted([PINK, TEAMX])
    assert none.snowflake_id not in by_id
    assert sub.id


async def _issue_example(db, roles, event):
    """developer (hand) → hacker (exclude developer) → team-x (require hacker).
    Created in reverse dependency order, so name order alone wouldn't do."""
    dev = await _label(db, "zz developer", DEV, scope="persistent")
    hacker = await _label(db, "yy hacker", HACKER, rule={
        "event_statuses": ["confirmed"], "verified": True,
        "platform_role_ids": [roles["invitee"].id, roles["sponsor"].id], "exclude_label_ids": [dev.id]})
    teamx = await _label(db, "aa team-x", TEAMX, rule={"verified": True, "require_label_ids": [hacker.id]})
    op = await _linked(db, "op.x@example.org", roles["invitee"])
    sponsor = await _linked(db, "sponsor.x@example.org", roles["sponsor"])
    coder = await _linked(db, "coder.x@example.org", roles["invitee"])
    unverified = await _linked(db, "unverified.x@example.org", roles["invitee"])
    for u in (op, sponsor, coder):
        await _participate(db, u, event, verified=True)
    await _participate(db, unverified, event)
    await _assign(db, dev, coder)
    return {"dev": dev, "hacker": hacker, "teamx": teamx, "op": op, "sponsor": sponsor,
            "coder": coder, "unverified": unverified}


async def test_dependency_chain_role_roster(client, db_session, bot, roles, active_event):
    x = await _issue_example(db_session, roles, active_event)

    body, by_id = await _roster(client, bot)

    assert body["managed_role_ids"] == sorted([DEV, HACKER, TEAMX])
    assert by_id == {
        x["op"].snowflake_id: sorted([HACKER, TEAMX]),
        x["sponsor"].snowflake_id: sorted([HACKER, TEAMX]),
        x["coder"].snowflake_id: [DEV],
    }
    assert body["count"] == 3
    # Same response shape as before #179.
    assert set(body) == {"generated_at", "active_event", "managed_role_ids", "members", "count"}
    assert all(set(m) == {"discord_id", "role_ids"} for m in body["members"])


async def test_counts_and_members_reflect_conditions(authenticated_admin_client, db_session, roles, active_event):
    c = authenticated_admin_client
    x = await _issue_example(db_session, roles, active_event)

    listed = {r["id"]: r for r in (await c.get("/api/admin/discord-roles")).json()["roles"]}
    assert listed[x["hacker"].id]["member_count"] == 2
    assert listed[x["teamx"].id]["member_count"] == 2
    assert listed[x["dev"].id]["member_count"] == 1

    # Only team-x is requested; its dependencies are computed but not returned.
    resp = await c.get(f"/api/admin/discord-roles/{x['teamx'].id}/members")
    assert resp.status_code == 200, resp.text
    assert {m["user_id"] for m in resp.json()["members"]} == {x["op"].id, x["sponsor"].id}

    labels = (await c.get(f"/api/admin/discord-roles/by-user?user_ids={x['coder'].id}")).json()["labels"]
    assert [l["id"] for l in labels[str(x["coder"].id)]] == [x["dev"].id]


async def test_inactive_referenced_label_holds_nobody(client, db_session, bot, roles, active_event):
    dev = await _label(db_session, "Developer", DEV, scope="persistent", is_active=False)
    a = await _label(db_session, "A", RED, scope="persistent")
    await _label(db_session, "Hacker", HACKER, rule={"event_statuses": ["confirmed"], "exclude_label_ids": [dev.id]})
    await _label(db_session, "Needs dev", TEAMX, rule={"event_statuses": ["confirmed"],
                                                       "require_label_ids": [dev.id]})
    await _label(db_session, "Needs dev or A", ALT, rule={"require_label_ids": [dev.id, a.id]})
    coder = await _linked(db_session, "coder.i@example.org", roles["invitee"])
    await _participate(db_session, coder, active_event)
    await _assign(db_session, dev, coder)
    await _assign(db_session, a, coder)

    body, by_id = await _roster(client, bot)

    assert DEV not in body["managed_role_ids"]
    assert by_id[coder.snowflake_id] == sorted([RED, HACKER, ALT])


async def test_between_events_event_label_in_conditions_holds_nobody(client, db_session, bot, roles, active_event):
    hacker = await _label(db_session, "Hacker", HACKER, rule={"event_statuses": ["confirmed"]})
    ev_dev = await _label(db_session, "Event dev", DEV)  # event label, hand-assigned
    # Persistent labels depending on event labels.
    await _label(db_session, "Alumni", RED, scope="persistent",
                 rule={"any_event_statuses": ["confirmed"], "exclude_label_ids": [ev_dev.id]})
    await _label(db_session, "Hacker lounge", TEAMX, scope="persistent",
                 rule={"any_event_statuses": ["confirmed"], "require_label_ids": [hacker.id]})
    lead = await _label(db_session, "Lounge by hand", ALT, scope="persistent",
                        rule={"require_label_ids": [hacker.id]})
    u = await _linked(db_session, "season.c@example.org", roles["invitee"])
    tagged = await _linked(db_session, "tagged.s@example.org", roles["invitee"])
    for p in (u, tagged):
        await _participate(db_session, p, active_event)
    await _assign(db_session, ev_dev, u, active_event)
    await _assign(db_session, lead, tagged)

    _, during = await _roster(client, bot)
    assert during[u.snowflake_id] == sorted([HACKER, DEV, TEAMX, ALT])

    # The request detached the fixture's Event from the session: reload it.
    (await db_session.get(Event, active_event.id)).is_active = False
    await db_session.commit()
    _, between = await _roster(client, bot)

    # The exclusion stops excluding; the requirement holds nobody; hand tags still count.
    assert between[u.snowflake_id] == [RED]
    assert between[tagged.snowflake_id] == sorted([RED, ALT])


async def test_label_condition_query_count_is_flat(client, db_session, bot, roles, active_event, async_engine):
    from sqlalchemy import event as sa_event
    dev = await _label(db_session, "Developer", DEV, scope="persistent")
    hacker = await _label(db_session, "Hacker", HACKER, rule={"event_statuses": ["confirmed"],
                                                               "exclude_label_ids": [dev.id]})
    await _label(db_session, "Team", TEAMX, rule={"require_label_ids": [hacker.id]})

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
        u = await _linked(db_session, f"fewc{i}.r@example.org", roles["invitee"])
        await _participate(db_session, u, active_event)
    few = await count_queries()
    for i in range(20):
        u = await _linked(db_session, f"manyc{i}.r@example.org", roles["invitee"])
        await _participate(db_session, u, active_event)
        if i % 4 == 0:
            await _assign(db_session, dev, u)
    assert await count_queries() == few


async def _create(c, name, snowflake, rule=None):
    resp = await c.post("/api/admin/discord-roles", json={"name": name, "discord_role_id": snowflake, "rule": rule})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def test_admin_label_conditions_saved_normalized_and_audited(authenticated_admin_client, db_session, roles):
    c = authenticated_admin_client
    dev = await _create(c, "Developer", DEV)
    a = await _create(c, "A", RED)
    hacker = await _create(c, "Hacker", HACKER, {"exclude_label_ids": [dev, dev], "require_label_ids": [a]})
    stored = (await c.get("/api/admin/discord-roles")).json()["roles"]
    assert next(r for r in stored if r["id"] == hacker)["rule"] == {
        "exclude_label_ids": [dev], "require_label_ids": [a]}
    resp = await c.put(f"/api/admin/discord-roles/{hacker}", json={"rule": {"exclude_label_ids": [a, dev]}})
    assert resp.status_code == 200, resp.text
    assert resp.json()["rule"] == {"exclude_label_ids": sorted([a, dev])}
    audit = (await db_session.execute(
        select(AuditLog).where(AuditLog.action == "DISCORD_ROLE_UPDATE"))).scalars().one()
    assert audit.details["changes"]["rule"] == {"exclude_label_ids": sorted([a, dev])}


async def test_admin_rejects_unknown_self_and_contradictory_references(authenticated_admin_client, db_session, roles):
    c = authenticated_admin_client
    a = await _create(c, "A", RED)
    resp = await c.post("/api/admin/discord-roles", json={
        "name": "X", "discord_role_id": PINK, "rule": {"exclude_label_ids": [99999]}})
    assert resp.status_code == 422 and "99999" in resp.json()["detail"]
    resp = await c.put(f"/api/admin/discord-roles/{a}", json={"rule": {"require_label_ids": [a]}})
    assert resp.status_code == 422 and "itself" in resp.json()["detail"]
    b = await _create(c, "B", PINK)
    resp = await c.put(f"/api/admin/discord-roles/{b}", json={
        "rule": {"require_label_ids": [a], "exclude_label_ids": [a]}})
    assert resp.status_code == 422


async def test_admin_rejects_cycles(authenticated_admin_client, db_session, roles):
    c = authenticated_admin_client
    a = await _create(c, "Alpha", RED)
    b = await _create(c, "Beta", PINK, {"exclude_label_ids": [a]})
    # 2-label cycle: Alpha requires Beta, Beta excludes Alpha.
    resp = await c.put(f"/api/admin/discord-roles/{a}", json={"rule": {"require_label_ids": [b]}})
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == "Label conditions would form a cycle: Alpha → Beta → Alpha"
    # 3-label cycle: Gamma → Beta → Alpha → Gamma.
    g = await _create(c, "Gamma", TEAMX, {"require_label_ids": [b]})
    resp = await c.put(f"/api/admin/discord-roles/{a}", json={"rule": {"exclude_label_ids": [g]}})
    assert resp.status_code == 422
    assert resp.json()["detail"] == "Label conditions would form a cycle: Alpha → Gamma → Beta → Alpha"
    # Nothing was saved.
    assert (await db_session.get(DiscordRole, a)).rule is None


async def test_admin_cycle_check_counts_inactive_labels(authenticated_admin_client, db_session, roles):
    c = authenticated_admin_client
    a = await _create(c, "Alpha", RED)
    b = await _create(c, "Beta", PINK, {"require_label_ids": [a]})
    await c.put(f"/api/admin/discord-roles/{b}", json={"is_active": False})
    resp = await c.put(f"/api/admin/discord-roles/{a}", json={"rule": {"exclude_label_ids": [b]}})
    assert resp.status_code == 422


async def test_delete_referenced_label_refused(authenticated_admin_client, db_session, roles):
    c = authenticated_admin_client
    dev = await _create(c, "Developer", DEV)
    hacker = await _create(c, "Hacker", HACKER, {"exclude_label_ids": [dev]})
    team = await _create(c, "Team", TEAMX, {"require_label_ids": [dev]})
    resp = await c.delete(f"/api/admin/discord-roles/{dev}")
    assert resp.status_code == 409
    assert f"Hacker (#{hacker})" in resp.json()["detail"] and f"Team (#{team})" in resp.json()["detail"]
    assert await db_session.get(DiscordRole, dev) is not None
    for rid in (hacker, team):
        assert (await c.put(f"/api/admin/discord-roles/{rid}", json={"clear_rule": True})).status_code == 200
    assert (await c.delete(f"/api/admin/discord-roles/{dev}")).status_code == 200


async def test_stored_cycle_fails_closed(client, db_session, bot, roles, active_event):
    """A cycle can only come from data edited outside the API: rule matches on
    the labels in it are ignored, hand assignments still count."""
    a = await _label(db_session, "A", RED, rule={"event_statuses": ["confirmed"]})
    b = await _label(db_session, "B", PINK, rule={"event_statuses": ["confirmed"], "exclude_label_ids": [a.id]})
    a.rule = {"event_statuses": ["confirmed"], "exclude_label_ids": [b.id]}
    ok = await _label(db_session, "Ok", HACKER, rule={"event_statuses": ["confirmed"]})
    u = await _linked(db_session, "cyc.c@example.org", roles["invitee"])
    tagged = await _linked(db_session, "cyctag.c@example.org", roles["invitee"])
    for p in (u, tagged):
        await _participate(db_session, p, active_event)
    await _assign(db_session, a, tagged, active_event)

    _, by_id = await _roster(client, bot)

    assert by_id[u.snowflake_id] == [HACKER]
    assert by_id[tagged.snowflake_id] == sorted([RED, HACKER])
    assert ok.id
