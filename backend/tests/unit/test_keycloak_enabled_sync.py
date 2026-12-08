"""Deactivated users are disabled in Keycloak (issue #10).

Covers the desired-state rule, queueing (gate, merge families), processing
(current state wins, create/already-exists paths), Keycloak being unreachable,
and the 14-day expiry of pending state rows. Keycloak is a FakeKeycloak behind
httpx.MockTransport (tests/keycloak_fake.py); only `_http_client` is patched.
"""
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.event import EventParticipation
from app.models.guardian_consent import GuardianConsent
from app.models.password_sync_queue import PasswordSyncQueue, SyncOperation
from app.models.user import User
from app.services.keycloak_sync_service import (
    KeycloakSyncService,
    desired_keycloak_enabled,
    queue_keycloak_state_sync,
)
from app.services.participant_service import ParticipantService
from app.services.retention_service import KEYCLOAK_STATE_ROW_TTL_DAYS, RetentionService
from app.utils.encryption import init_encryptor
from tests import keycloak_fake
from tests.personal_data_seed import make_user

pytestmark = pytest.mark.asyncio

keycloak = keycloak_fake.keycloak  # fixture

USERNAME = "kc.tester01"


@pytest.fixture(autouse=True)
def _encryptor(test_settings):
    init_encryptor(test_settings.ENCRYPTION_KEY)


async def _rows(db, user_id, *ops):
    q = select(PasswordSyncQueue).where(PasswordSyncQueue.user_id == user_id)
    if ops:
        q = q.where(PasswordSyncQueue.operation.in_([o.value for o in ops]))
    db.expire_all()
    return (await db.execute(q.order_by(PasswordSyncQueue.id))).scalars().all()


async def _is_active(db, user_id):
    return (await db.execute(select(User.is_active).where(User.id == user_id))).scalar_one()


async def _pending_ops(db, user_id):
    return sorted(r.operation for r in await _rows(db, user_id) if not r.synced)


async def _with_username(db, user, username=USERNAME):
    user.pandas_username = username
    await db.commit()
    return user


async def _cleared_minor(db, event, email="minor.kc@example.org", username="kc.minor01"):
    """A minor (under 18 at the event) with an activated participation and valid consent."""
    guardian = await make_user(db, "guardian.kc@example.org", "Gina", "Guardian")
    db.add(EventParticipation(user_id=guardian.id, event_id=event.id, status="confirmed"))
    minor = await make_user(
        db, email, "Mo", "Minor", is_active=True, pandas_username=username,
        adult_on=date(date.today().year + 2, 1, 1),
        guardian_user_id=guardian.id, guardian_link_status="confirmed",
    )
    participation = EventParticipation(user_id=minor.id, event_id=event.id, status="confirmed",
                                       activated_at=datetime.now(timezone.utc))
    db.add(participation)
    db.add(GuardianConsent(minor_user_id=minor.id, guardian_user_id=guardian.id, event_id=event.id,
                           relationship_type="parent", guardian_name_typed="Gina Guardian",
                           consent_text_version="v1"))
    await db.commit()
    return minor, participation


# ------------------------------------------------------------------ 1. rule

async def test_rule_active_adult_inactive_and_none(db_session, active_event, invitee_user):
    assert await desired_keycloak_enabled(db_session, invitee_user) is True
    invitee_user.is_active = False
    assert await desired_keycloak_enabled(db_session, invitee_user) is False
    assert await desired_keycloak_enabled(db_session, None) is False


async def test_rule_minor_suspended_or_never_activated(db_session, active_event):
    minor, participation = await _cleared_minor(db_session, active_event)
    assert await desired_keycloak_enabled(db_session, minor) is True

    participation.suspended_at = datetime.now(timezone.utc)
    await db_session.commit()
    assert await desired_keycloak_enabled(db_session, minor) is False

    participation.suspended_at = None
    participation.activated_at = None   # never activated
    await db_session.commit()
    assert await desired_keycloak_enabled(db_session, minor) is False


async def test_rule_uses_latest_unarchived_event_after_deactivation(db_session, active_event):
    minor, participation = await _cleared_minor(db_session, active_event)
    participation.suspended_at = datetime.now(timezone.utc)
    active_event.is_active = False      # event over, its Keycloak may still be up
    await db_session.commit()
    assert await desired_keycloak_enabled(db_session, minor) is False

    participation.suspended_at = None
    await db_session.commit()
    assert await desired_keycloak_enabled(db_session, minor) is True


# ------------------------------------------------------- 2-3. queue merging

async def test_password_change_does_not_overwrite_pending_disable(db_session, active_event,
                                                                  invitee_user, keycloak):
    user = await _with_username(db_session, invitee_user)
    kc_id = keycloak.add_user(USERNAME)
    user.is_active = False
    await queue_keycloak_state_sync(db_session, user)
    await KeycloakSyncService(db_session).queue_user_sync(
        user.id, USERNAME, "new-password-1", SyncOperation.UPDATE_PASSWORD)
    await db_session.commit()
    assert await _pending_ops(db_session, user.id) == ["disable_user", "update_password"]

    result = await KeycloakSyncService(db_session).process_sync_queue()
    assert result == {"synced": 2, "failed": 0, "skipped": 0}
    assert (kc_id, {"enabled": False}) in keycloak.puts
    assert keycloak.passwords == [kc_id]
    assert keycloak.users[USERNAME]["enabled"] is False
    assert await _pending_ops(db_session, user.id) == []


async def test_state_row_does_not_overwrite_pending_create(db_session, active_event,
                                                           invitee_user, keycloak):
    user = await _with_username(db_session, invitee_user)
    await KeycloakSyncService(db_session).queue_user_sync(
        user.id, USERNAME, "first-password", SyncOperation.CREATE_USER)
    user.is_active = False
    await queue_keycloak_state_sync(db_session, user)
    await db_session.commit()
    rows = await _rows(db_session, user.id)
    assert sorted(r.operation for r in rows) == ["create_user", "disable_user"]
    create = next(r for r in rows if r.operation == "create_user")
    assert create.encrypted_password is not None


async def test_several_pending_credential_rows_merge_without_error(db_session, invitee_user, keycloak):
    user = await _with_username(db_session, invitee_user)
    for op in (SyncOperation.CREATE_USER, SyncOperation.UPDATE_PASSWORD):
        db_session.add(PasswordSyncQueue(user_id=user.id, username=USERNAME, operation=op.value))
    db_session.add(PasswordSyncQueue(user_id=user.id, username=USERNAME,
                                     operation=SyncOperation.DISABLE_USER.value))
    await db_session.commit()

    await KeycloakSyncService(db_session).queue_user_sync(
        user.id, USERNAME, "latest-password", SyncOperation.CREATE_USER)
    await db_session.commit()
    assert await _pending_ops(db_session, user.id) == ["create_user", "disable_user"]


async def test_state_rows_merge_into_one(db_session, active_event, invitee_user, keycloak):
    user = await _with_username(db_session, invitee_user)
    user.is_active = False
    await queue_keycloak_state_sync(db_session, user)
    user.is_active = True
    await queue_keycloak_state_sync(db_session, user)
    await db_session.commit()
    assert await _pending_ops(db_session, user.id) == ["enable_user"]


# ------------------------------------------------ 4. current state is applied

async def test_processing_applies_current_state_not_queued_one(db_session, active_event,
                                                               invitee_user, keycloak):
    user = await _with_username(db_session, invitee_user)
    kc_id = keycloak.add_user(USERNAME, enabled=False)
    user.is_active = False
    await queue_keycloak_state_sync(db_session, user)
    await db_session.commit()
    (row,) = await _rows(db_session, user.id)
    row_id = row.id
    assert row.operation == "disable_user"

    user.is_active = True               # reactivated without queueing
    await db_session.commit()
    await KeycloakSyncService(db_session).process_sync_queue()

    assert keycloak.puts == [(kc_id, {"enabled": True})]
    db_session.expire_all()
    row = await db_session.get(PasswordSyncQueue, row_id)
    assert row.synced is True and row.operation == "enable_user"


async def test_user_missing_in_keycloak_counts_as_done(db_session, active_event, invitee_user, keycloak):
    user = await _with_username(db_session, invitee_user)
    user.is_active = False
    await queue_keycloak_state_sync(db_session, user)
    await db_session.commit()
    result = await KeycloakSyncService(db_session).process_sync_queue()
    assert result["synced"] == 1 and keycloak.puts == []


# ---------------------------------------------- 5. create / already exists

async def _inactive_with_create_row(db, user):
    user = await _with_username(db, user)
    user.is_active = False
    await KeycloakSyncService(db).queue_user_sync(
        user.id, USERNAME, "some-password", SyncOperation.CREATE_USER)
    await db.commit()
    return user


async def test_create_inactive_user_is_disabled(db_session, active_event, invitee_user, keycloak):
    await _inactive_with_create_row(db_session, invitee_user)
    await KeycloakSyncService(db_session).process_sync_queue()
    assert len(keycloak.created) == 1 and keycloak.created[0]["enabled"] is False
    assert keycloak.users[USERNAME]["enabled"] is False


async def test_create_active_user_is_enabled(db_session, active_event, invitee_user, keycloak):
    user = await _with_username(db_session, invitee_user)
    await KeycloakSyncService(db_session).queue_user_sync(
        user.id, USERNAME, "some-password", SyncOperation.CREATE_USER)
    await db_session.commit()
    await KeycloakSyncService(db_session).process_sync_queue()
    assert keycloak.created[0]["enabled"] is True


async def test_create_existing_user_precheck_sends_disabled(db_session, active_event,
                                                            invitee_user, keycloak):
    kc_id = keycloak.add_user(USERNAME, enabled=True)
    await _inactive_with_create_row(db_session, invitee_user)
    await KeycloakSyncService(db_session).process_sync_queue()
    assert keycloak.created == []
    assert [b["enabled"] for i, b in keycloak.puts if i == kc_id] == [False]
    assert keycloak.users[USERNAME]["enabled"] is False


async def test_create_conflict_409_sends_disabled(db_session, active_event, invitee_user, keycloak):
    keycloak.race_on_create = True
    await _inactive_with_create_row(db_session, invitee_user)
    await KeycloakSyncService(db_session).process_sync_queue()
    assert len(keycloak.created) == 1
    assert keycloak.enabled_puts() == [False]
    assert keycloak.users[USERNAME]["enabled"] is False


# ---------------------------------------------------------- 6. unreachable

async def test_unreachable_keycloak_leaves_rows_pending_without_retries(db_session, active_event,
                                                                       invitee_user, keycloak):
    keycloak.healthy = False
    user = await _with_username(db_session, invitee_user)
    user.is_active = False
    await queue_keycloak_state_sync(db_session, user)
    await db_session.commit()

    result = await KeycloakSyncService(db_session).process_sync_queue()
    assert result == {"synced": 0, "failed": 0, "skipped": 1}
    (row,) = await _rows(db_session, user.id)
    assert row.synced is False and row.retry_count == 0 and row.operation == "disable_user"


# ------------------------------------------------------ 7. queue conditions

async def test_no_row_without_keycloak_username(db_session, active_event, invitee_user, keycloak):
    assert invitee_user.pandas_username is None
    invitee_user.is_active = False
    await queue_keycloak_state_sync(db_session, invitee_user)
    await db_session.commit()
    assert await _rows(db_session, invitee_user.id) == []


@pytest.mark.parametrize("setting,value", [("KEYCLOAK_URL", ""), ("PASSWORD_SYNC_ENABLED", False)])
async def test_no_row_when_keycloak_sync_not_configured(db_session, active_event, invitee_user,
                                                        keycloak, monkeypatch, setting, value):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), setting, value)
    user = await _with_username(db_session, invitee_user)
    uid = user.id
    await ParticipantService(db_session).update_participant(uid, is_active=False)
    assert await _is_active(db_session, uid) is False
    assert await _rows(db_session, uid) == []


async def test_update_participant_queues_only_on_change(db_session, active_event, invitee_user,
                                                        keycloak):
    uid = (await _with_username(db_session, invitee_user)).id
    service = ParticipantService(db_session)
    await service.update_participant(uid, is_active=True, first_name="Same")
    await service.update_participant(uid, is_active=None)   # "no value": leave it
    assert await _is_active(db_session, uid) is True
    assert await _rows(db_session, uid) == []

    await service.update_participant(uid, is_active=False)
    assert await _pending_ops(db_session, uid) == ["disable_user"]


# --------------------------------------------------- expiry (data_retention)

async def test_retention_expires_old_pending_state_rows(db_session, invitee_user, test_settings):
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=KEYCLOAK_STATE_ROW_TTL_DAYS + 1)
    recent = now - timedelta(days=KEYCLOAK_STATE_ROW_TTL_DAYS - 1)
    uid = invitee_user.id

    def row(op, created_at, synced=False):
        return PasswordSyncQueue(user_id=uid, username=USERNAME, operation=op.value,
                                 created_at=created_at, synced=synced,
                                 synced_at=created_at if synced else None)

    rows = {
        "old_disable": row(SyncOperation.DISABLE_USER, old),
        "old_enable": row(SyncOperation.ENABLE_USER, old),
        "recent_disable": row(SyncOperation.DISABLE_USER, recent),
        "old_synced_disable": row(SyncOperation.DISABLE_USER, old, synced=True),
        "old_create": row(SyncOperation.CREATE_USER, old),
    }
    db_session.add_all(rows.values())
    await db_session.commit()
    ids = {k: r.id for k, r in rows.items()}

    svc = RetentionService(db_session, settings=test_settings, now=now)
    assert await svc.purge_stale_keycloak_state_rows(dry_run=True) == {"deleted": 2}
    assert len(await _rows(db_session, uid)) == 5

    assert await svc.purge_stale_keycloak_state_rows(dry_run=False) == {"deleted": 2}
    left = {r.id for r in await _rows(db_session, uid)}
    assert left == {ids["recent_disable"], ids["old_synced_disable"], ids["old_create"]}

    results = await RetentionService(db_session, settings=test_settings, now=now).run_all(dry_run=True)
    assert results["keycloak_state_rows"] == {"deleted": 0}
