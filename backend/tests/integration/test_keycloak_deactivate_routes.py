"""Admin edits reach Keycloak: deactivation disables the account (#10), and a
password change on the edit form queues the new password (#130).

Production-like sessions (`split_client`: one session per request); results are
read back through a separate session.
"""
import secrets
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.password_sync_queue import PasswordSyncQueue
from app.models.session import Session
from app.models.user import User
from tests import keycloak_fake
from tests.integration import test_split_sessions
from tests.integration.test_split_sessions import _fresh, _login
from tests.personal_data_seed import make_user

pytestmark = pytest.mark.asyncio

# Fixtures from other modules (pytest collects them by name in this module).
keycloak = keycloak_fake.keycloak
split_client = test_split_sessions.split_client


async def _person(db, n):
    user = await make_user(db, f"kc.route{n:02d}@example.org", is_active=True,
                           pandas_username=f"kc.tester{n:02d}")
    for _ in range(2):
        db.add(Session(user_id=user.id, session_token=secrets.token_urlsafe(24),
                       expires_at=datetime.now(timezone.utc) + timedelta(hours=24)))
    await db.commit()
    return user.id


async def _query(async_engine, stmt):
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        return (await s.execute(stmt)).all()


async def _pending_state_ops(async_engine, user_id):
    rows = await _query(async_engine, select(PasswordSyncQueue.operation).where(
        PasswordSyncQueue.user_id == user_id, PasswordSyncQueue.synced.is_(False)))
    return sorted(r[0] for r in rows)


async def _active_sessions(async_engine, user_id):
    rows = await _query(async_engine, select(func.count()).select_from(Session).where(
        Session.user_id == user_id, Session.is_active.is_(True)))
    return rows[0][0]


async def test_put_deactivate_queues_disable_and_revokes_sessions(
        split_client, async_engine, db_session, admin_user, active_event, keycloak):
    uid = await _person(db_session, 1)
    await _login(split_client, admin_user.email, "admin123")

    r = await split_client.put(f"/api/admin/participants/{uid}", json={"is_active": False})
    assert r.status_code == 200, r.text

    assert (await _fresh(async_engine, User, uid)).is_active is False
    assert await _pending_state_ops(async_engine, uid) == ["disable_user"]
    assert await _active_sessions(async_engine, uid) == 0


async def test_put_with_unchanged_is_active_queues_nothing(
        split_client, async_engine, db_session, admin_user, active_event, keycloak):
    uid = await _person(db_session, 2)
    await _login(split_client, admin_user.email, "admin123")

    # The admin Users edit form sends is_active on every save.
    r = await split_client.put(f"/api/admin/participants/{uid}",
                               json={"is_active": True, "first_name": "Renamed"})
    assert r.status_code == 200, r.text

    assert (await _fresh(async_engine, User, uid)).first_name == "Renamed"
    assert await _pending_state_ops(async_engine, uid) == []
    assert await _active_sessions(async_engine, uid) == 2


async def test_bulk_deactivate_then_activate(
        split_client, async_engine, db_session, admin_user, active_event, keycloak):
    a, b = await _person(db_session, 3), await _person(db_session, 4)
    await _login(split_client, admin_user.email, "admin123")

    r = await split_client.post("/api/admin/participants/bulk",
                                json={"participant_ids": [a, b], "action": "deactivate"})
    assert r.status_code == 200, r.text
    assert r.json()["affected_count"] == 2
    for uid in (a, b):
        assert (await _fresh(async_engine, User, uid)).is_active is False
        assert await _pending_state_ops(async_engine, uid) == ["disable_user"]
        assert await _active_sessions(async_engine, uid) == 0

    r = await split_client.post("/api/admin/participants/bulk",
                                json={"participant_ids": [a, b], "action": "activate"})
    assert r.status_code == 200, r.text
    for uid in (a, b):
        assert (await _fresh(async_engine, User, uid)).is_active is True
        assert await _pending_state_ops(async_engine, uid) == ["enable_user"]

    # Activating already-active users changes nothing and queues nothing more.
    r = await split_client.post("/api/admin/participants/bulk",
                                json={"participant_ids": [a, b], "action": "activate"})
    assert r.json()["affected_count"] == 2
    rows = await _query(async_engine, select(func.count()).select_from(PasswordSyncQueue))
    assert rows[0][0] == 2


async def test_deactivate_without_keycloak_configured_queues_nothing(
        split_client, async_engine, db_session, admin_user, active_event, keycloak, monkeypatch):
    from app.config import get_settings
    assert get_settings().PASSWORD_SYNC_ENABLED is True   # only the URL is missing
    monkeypatch.setattr(get_settings(), "KEYCLOAK_URL", "")
    uid = await _person(db_session, 5)
    await _login(split_client, admin_user.email, "admin123")

    r = await split_client.put(f"/api/admin/participants/{uid}", json={"is_active": False})
    assert r.status_code == 200, r.text
    assert (await _fresh(async_engine, User, uid)).is_active is False
    assert await _pending_state_ops(async_engine, uid) == []
    assert await _active_sessions(async_engine, uid) == 0


# --- Admin password change on the participant edit form (#130) ---

async def _pending_password_rows(async_engine, user_id):
    return await _query(async_engine, select(PasswordSyncQueue).where(
        PasswordSyncQueue.user_id == user_id, PasswordSyncQueue.synced.is_(False),
        PasswordSyncQueue.operation == "update_password"))


async def test_put_new_password_queues_update_password(
        split_client, async_engine, db_session, admin_user, active_event, keycloak):
    from app.utils.encryption import decrypt_field
    uid = await _person(db_session, 6)
    await _login(split_client, admin_user.email, "admin123")

    r = await split_client.put(f"/api/admin/participants/{uid}",
                               json={"pandas_password": "New-Pass-4821"})
    assert r.status_code == 200, r.text

    rows = await _pending_password_rows(async_engine, uid)
    assert len(rows) == 1
    (row,) = rows[0]
    assert row.username == "kc.tester06"
    assert decrypt_field(row.encrypted_password) == "New-Pass-4821"
    user = await _fresh(async_engine, User, uid)
    assert user.pandas_password == "New-Pass-4821" and user.keycloak_synced is False
    assert await _active_sessions(async_engine, uid) == 0

    # A second change replaces the pending row instead of adding another.
    r = await split_client.put(f"/api/admin/participants/{uid}",
                               json={"pandas_password": "Newer-Pass-7302"})
    assert r.status_code == 200, r.text
    rows = await _pending_password_rows(async_engine, uid)
    assert len(rows) == 1 and decrypt_field(rows[0][0].encrypted_password) == "Newer-Pass-7302"


async def test_put_without_password_change_queues_no_password_sync(
        split_client, async_engine, db_session, admin_user, active_event, keycloak):
    uid = await _person(db_session, 7)
    await _login(split_client, admin_user.email, "admin123")

    r = await split_client.put(f"/api/admin/participants/{uid}", json={"first_name": "Renamed"})
    assert r.status_code == 200, r.text
    assert await _pending_password_rows(async_engine, uid) == []


async def test_put_password_without_keycloak_configured_queues_nothing(
        split_client, async_engine, db_session, admin_user, active_event, keycloak, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "KEYCLOAK_URL", "")
    uid = await _person(db_session, 8)
    await _login(split_client, admin_user.email, "admin123")

    r = await split_client.put(f"/api/admin/participants/{uid}",
                               json={"pandas_password": "New-Pass-4821"})
    assert r.status_code == 200, r.text
    assert (await _fresh(async_engine, User, uid)).pandas_password == "New-Pass-4821"
    assert await _pending_password_rows(async_engine, uid) == []


async def test_put_password_for_user_without_keycloak_account_queues_nothing(
        split_client, async_engine, db_session, admin_user, active_event, keycloak):
    user = await make_user(db_session, "kc.noaccount@example.org", is_active=True, pandas_username=None)
    uid = user.id
    await _login(split_client, admin_user.email, "admin123")

    r = await split_client.put(f"/api/admin/participants/{uid}",
                               json={"pandas_password": "New-Pass-4821"})
    assert r.status_code == 200, r.text
    assert await _pending_password_rows(async_engine, uid) == []
