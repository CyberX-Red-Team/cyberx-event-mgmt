"""Event SSH private key encrypted at rest (#149).

- Writes through the admin and event APIs store ciphertext; reads (admin
  edit form, participant download, redirector SSH) get the PEM.
- Legacy plaintext rows still read, and the startup pass encrypts them once.
"""
from datetime import date

import pytest
from sqlalchemy import select

from app.models.event import Event, EventParticipation, generate_slug
from app.models.redirector import Redirector
from app.services.event_key_encryption import encrypt_plaintext_event_keys
from app.services.infra_key_service import resolve_for_redirector
from app.utils.encryption import decrypt_field, encrypt_field, is_fernet_token
from app.utils.ssh_keys import generate_ssh_keypair

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _stored(db, event_id):
    db.expire_all()
    return (await db.execute(select(Event.ssh_private_key).where(Event.id == event_id))).scalar_one()


async def test_admin_update_encrypts_and_edit_form_decrypts(authenticated_admin_client, db_session, active_event):
    pub, priv = generate_ssh_keypair()
    r = await authenticated_admin_client.put(
        f"/api/admin/events/{active_event.id}", json={"ssh_public_key": pub, "ssh_private_key": priv})
    assert r.status_code == 200, r.text
    stored = await _stored(db_session, active_event.id)
    assert is_fernet_token(stored) and decrypt_field(stored) == priv

    r = await authenticated_admin_client.get(f"/api/admin/events/{active_event.id}")
    assert r.status_code == 200, r.text
    assert r.json()["event"]["ssh_private_key"] == priv

    # Saving the form again with the same key is not a change and doesn't re-encrypt.
    r = await authenticated_admin_client.put(
        f"/api/admin/events/{active_event.id}", json={"ssh_private_key": priv, "event_location": "Online"})
    assert r.status_code == 200, r.text
    assert await _stored(db_session, active_event.id) == stored

    # Clearing it stores NULL.
    r = await authenticated_admin_client.put(f"/api/admin/events/{active_event.id}", json={"ssh_private_key": None})
    assert r.status_code == 200, r.text
    assert await _stored(db_session, active_event.id) is None


async def test_event_api_update_encrypts(authenticated_admin_client, db_session, active_event):
    _, priv = generate_ssh_keypair()
    r = await authenticated_admin_client.put(f"/api/events/{active_event.id}", json={"ssh_private_key": priv})
    assert r.status_code == 200, r.text
    assert "ssh_private_key" not in r.json()
    stored = await _stored(db_session, active_event.id)
    assert is_fernet_token(stored) and decrypt_field(stored) == priv


async def test_participant_download_gets_pem(client, db_session, active_event, invitee_user):
    _, priv = generate_ssh_keypair()
    active_event.set_ssh_private_key(priv)
    db_session.add(EventParticipation(user_id=invitee_user.id, event_id=active_event.id, status="confirmed"))
    await db_session.commit()
    r = await client.post("/api/auth/login", json={"username": invitee_user.email, "password": "invitee123"})
    assert r.status_code == 200, r.text
    client.cookies.set("session_token", r.cookies.get("session_token"))
    r = await client.get(f"/api/events/{active_event.id}/ssh-private-key")
    assert r.status_code == 200, r.text
    assert r.json()["ssh_private_key"] == priv and r.json()["has_ssh_key"] is True


async def test_redirector_ssh_gets_pem(db_session, active_event):
    _, priv = generate_ssh_keypair()
    active_event.set_ssh_private_key(priv)
    r = Redirector(name="byod", current_ip="192.0.2.20", ssh_port=22, ssh_username="root",
                   use_infrastructure_key=True)
    db_session.add(r)
    await db_session.commit()
    assert (await resolve_for_redirector(db_session, r)).private_key_pem == priv


async def test_legacy_plaintext_reads_then_startup_encrypts_once(db_session, active_event):
    _, priv = generate_ssh_keypair()
    other = Event(name="Old", slug=generate_slug("Old"), year=2025, is_active=False,
                  start_date=date(2025, 6, 1), end_date=date(2025, 6, 5))
    db_session.add(other)
    active_event.ssh_private_key = priv          # pre-#149 plaintext row
    other.ssh_private_key = encrypt_field(priv)  # already encrypted
    await db_session.commit()
    assert active_event.get_ssh_private_key() == priv
    event_id, other_id = active_event.id, other.id

    assert await encrypt_plaintext_event_keys(db_session) == 1
    stored = await _stored(db_session, event_id)
    assert is_fernet_token(stored) and decrypt_field(stored) == priv
    assert await encrypt_plaintext_event_keys(db_session) == 0   # idempotent
    assert await _stored(db_session, event_id) == stored
    assert decrypt_field(await _stored(db_session, other_id)) == priv  # not double-encrypted
