"""Participants can see whether the event SSH key works (#168).

- available-templates flags templates with their own key (has_ssh_key), so the
  portal can say "admin access only".
- The participant instance list sets event_key_access from the fingerprint
  saved on the instance: True for the event key, False for a template's own
  key or an event key replaced since, None for instances without one.
"""
import uuid

import pytest
import pytest_asyncio

from app.models.instance import Instance
from app.models.instance_template import InstanceTemplate
from app.utils.ssh_keys import generate_ssh_keypair, public_key_fingerprint

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _real_external_calls(monkeypatch):
    monkeypatch.delenv("STAGING_STUB_EXTERNALS", raising=False)


@pytest_asyncio.fixture
async def event(db_session, active_event):
    public, private = generate_ssh_keypair("event")
    active_event.vpn_available = True
    active_event.ssh_public_key = public
    active_event.ssh_private_key = private
    await db_session.commit()
    return active_event


async def _template(db, event, creator, name, public_key=None):
    t = InstanceTemplate(
        name=name, provider="digitalocean", provider_size_slug="s-1vcpu-1gb",
        provider_region="nyc1", image_id="ubuntu-22-04-x64", event_id=event.id,
        created_by_user_id=creator.id, is_active=True, ssh_public_key=public_key,
    )
    db.add(t)
    await db.commit()
    return t


async def _instance(db, event, owner, name, fingerprint):
    inst = Instance(
        name=name, image_id="ubuntu", provider="digitalocean", status="ACTIVE",
        provider_instance_id=f"fake-{uuid.uuid4().hex[:12]}", event_id=event.id,
        created_by_user_id=owner.id, assigned_to_user_id=owner.id,
        ssh_key_fingerprint=fingerprint,
    )
    db.add(inst)
    await db.commit()
    return inst


async def test_available_templates_flag_own_key(authenticated_invitee_client, db_session, event, admin_user):
    own_public, _ = generate_ssh_keypair("template")
    await _template(db_session, event, admin_user, "Event-key box")
    await _template(db_session, event, admin_user, "Admin-only box", public_key=own_public)

    r = await authenticated_invitee_client.get("/api/participants/available-templates")

    assert r.status_code == 200, r.text
    flags = {t["name"]: t["has_ssh_key"] for t in r.json()}
    assert flags == {"Event-key box": False, "Admin-only box": True}


async def test_instance_list_says_whether_event_key_works(
    authenticated_invitee_client, db_session, event, invitee_user
):
    own_public, _ = generate_ssh_keypair("template")
    old_public, _ = generate_ssh_keypair("old-event")
    await _instance(db_session, event, invitee_user, "event-key", public_key_fingerprint(event.ssh_public_key))
    await _instance(db_session, event, invitee_user, "template-key", public_key_fingerprint(own_public))
    await _instance(db_session, event, invitee_user, "rotated", public_key_fingerprint(old_public))
    await _instance(db_session, event, invitee_user, "legacy", None)

    r = await authenticated_invitee_client.get("/api/participants/instances")

    assert r.status_code == 200, r.text
    access = {i["name"]: i["event_key_access"] for i in r.json()["items"]}
    assert access == {"event-key": True, "template-key": False, "rotated": False, "legacy": None}
