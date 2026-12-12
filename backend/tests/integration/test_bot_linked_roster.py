"""GET /api/bot/linked-roster (#162).

Every active user linked to Discord, across all events and roles, so the
bot's /prune can find guild members not linked to an active portal account.
"""
import hashlib

import pytest

from app.models.service_api_key import ServiceAPIKey
from tests.personal_data_seed import make_event, make_user

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

TOKEN = "cxk_test_bot_linked"
URL = "/api/bot/linked-roster"


async def _api_key(db, scopes=("bot.manage_roles",), token=TOKEN):
    db.add(ServiceAPIKey(name="cipherbot", key_hash=hashlib.sha256(token.encode()).hexdigest(),
                         key_prefix=token[:12], scopes=list(scopes), is_active=True))
    await db.commit()
    return {"Authorization": f"Bearer {token}"}


async def test_lists_active_linked_users_across_roles_and_events(client, db_session):
    headers = await _api_key(db_session)
    # Linked users with no participation in any active event still count.
    await make_event(db_session, name="Past Event", year=2025, is_active=False)
    await make_user(db_session, "inv.l@example.org", role="invitee", snowflake_id="300000000000000003")
    await make_user(db_session, "spo.l@example.org", role="sponsor", snowflake_id="300000000000000001")
    await make_user(db_session, "adm.l@example.org", role="admin", snowflake_id="300000000000000002")
    # Left out: deactivated, never linked, blank link.
    await make_user(db_session, "off.l@example.org", snowflake_id="300000000000000009", is_active=False)
    await make_user(db_session, "none.l@example.org")
    await make_user(db_session, "blank.l@example.org", snowflake_id="")

    resp = await client.get(URL, headers=headers)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["discord_ids"] == ["300000000000000001", "300000000000000002", "300000000000000003"]
    assert body["count"] == 3
    assert body["generated_at"]


async def test_empty_when_nobody_linked(client, db_session):
    headers = await _api_key(db_session)
    await make_user(db_session, "none.l@example.org")

    body = (await client.get(URL, headers=headers)).json()

    assert body["discord_ids"] == [] and body["count"] == 0


async def test_wrong_scope_is_403(client, db_session):
    headers = await _api_key(db_session, scopes=("bot.lookup",), token="cxk_test_lookup_only")
    assert (await client.get(URL, headers=headers)).status_code == 403


async def test_unknown_key_is_401(client, db_session):
    await _api_key(db_session)
    headers = {"Authorization": "Bearer cxk_test_not_a_real_key"}
    assert (await client.get(URL, headers=headers)).status_code == 401
