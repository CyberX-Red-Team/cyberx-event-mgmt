"""Per-template SSH keys (#147).

- Admin API: generate / paste / remove / download, audit, encryption at rest.
- Cloud-init: a template key replaces the event key; the fingerprint of the
  key put on the instance is saved.
- Redirector SSH: every path resolves the key through infra_key_service:
  template key, else the instance's own event key (not "whatever event is
  active now"), else the active event; BYOD uses the active event.

Only InstanceService._create_and_save and run_test_connection are replaced
(methods/functions, never whole classes).
"""
from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.audit_log import AuditLog
from app.models.cloud_init_template import CloudInitTemplate
from app.models.event import Event, generate_slug
from app.models.instance import Instance
from app.models.instance_template import InstanceTemplate
from app.models.redirector import Redirector
from app.services import infra_key_service
from app.services.infra_key_service import InfraKeyUnavailable, resolve_for_redirector
from app.services.instance_service import InstanceService
from app.utils.encryption import decrypt_field, encrypt_field
from app.utils.ssh_keys import generate_ssh_keypair, public_key_fingerprint

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

API = "/api/admin/instance-templates"


def _pair(comment):
    return generate_ssh_keypair(comment=comment)


@pytest_asyncio.fixture
async def event_keys(db_session, active_event):
    pub, priv = _pair("event-active")
    active_event.ssh_public_key, active_event.ssh_private_key = pub, priv
    await db_session.commit()
    return pub, priv


async def _template(db, event=None, *, is_redirector=False, key=None, name="Teamserver"):
    t = InstanceTemplate(
        name=name, provider="digitalocean", provider_size_slug="s-1vcpu-1gb",
        provider_region="nyc1", image_id="ubuntu", event_id=event.id if event else None,
        is_active=True, is_redirector=is_redirector,
    )
    if key:
        t.ssh_public_key, t.ssh_private_key = key[0], encrypt_field(key[1])
    db.add(t)
    await db.commit()
    await db.refresh(t)
    return t


async def _old_event(db, keys):
    e = Event(name="Old Event", slug=generate_slug("Old Event"), year=2025, is_active=False,
              start_date=date(2025, 6, 1), end_date=date(2025, 6, 5),
              ssh_public_key=keys[0], ssh_private_key=keys[1])
    db.add(e)
    await db.commit()
    return e


async def _instance(db, *, template=None, event=None, fingerprint=None):
    i = Instance(name="box", image_id="ubuntu", provider="digitalocean", status="ACTIVE",
                 instance_template_id=template.id if template else None,
                 event_id=event.id if event else None, ssh_key_fingerprint=fingerprint)
    db.add(i)
    await db.commit()
    return i


async def _redirector(db, *, instance=None, name="r1"):
    r = Redirector(name=name, current_ip="192.0.2.10", ssh_port=22, ssh_username="root",
                   use_infrastructure_key=True, instance_id=instance.id if instance else None)
    db.add(r)
    await db.commit()
    return r


# ─── admin API ───────────────────────────────────────────────────────

async def test_generate_download_remove(authenticated_admin_client, db_session):
    t = await _template(db_session)
    tid = t.id

    async def reload():
        db_session.expire_all()
        return await db_session.get(InstanceTemplate, tid)

    r = await authenticated_admin_client.post(f"{API}/{t.id}/ssh-key/generate")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["has_ssh_key"] and body["has_ssh_private_key"]
    assert body["ssh_key_fingerprint"].startswith("SHA256:")
    assert "ssh_private_key" not in body

    t = await reload()
    assert "PRIVATE KEY" not in t.ssh_private_key           # encrypted at rest
    assert "PRIVATE KEY" in decrypt_field(t.ssh_private_key)

    r = await authenticated_admin_client.get(f"{API}/{tid}/ssh-key/private")
    assert r.status_code == 200
    assert r.json()["ssh_private_key"] == decrypt_field(t.ssh_private_key)

    listed = (await authenticated_admin_client.get(API)).json()["items"][0]
    assert listed["has_ssh_key"] is True and "ssh_private_key" not in listed

    r = await authenticated_admin_client.delete(f"{API}/{tid}/ssh-key")
    assert r.json()["has_ssh_key"] is False
    t = await reload()
    assert t.ssh_public_key is None and t.ssh_private_key is None

    actions = (await db_session.execute(
        select(AuditLog.action).where(AuditLog.resource_type == "INSTANCE_TEMPLATE")
    )).scalars().all()
    assert set(actions) == {"TEMPLATE_SSH_KEY_GENERATE", "TEMPLATE_SSH_KEY_DOWNLOAD",
                            "TEMPLATE_SSH_KEY_REMOVE"}


async def test_paste_public_key(authenticated_admin_client, db_session):
    t = await _template(db_session)
    pub, _ = _pair("mine")
    r = await authenticated_admin_client.put(f"{API}/{t.id}/ssh-key", json={"public_key": pub})
    assert r.status_code == 200, r.text
    assert r.json()["has_ssh_key"] and not r.json()["has_ssh_private_key"]
    # No private half: nothing to download.
    assert (await authenticated_admin_client.get(f"{API}/{t.id}/ssh-key/private")).status_code == 404

    bad = await authenticated_admin_client.put(f"{API}/{t.id}/ssh-key", json={"public_key": "not a key"})
    assert bad.status_code == 400
    # A public-only template can't become a redirector template.
    r = await authenticated_admin_client.patch(f"{API}/{t.id}", json={"is_redirector": True})
    assert r.status_code == 400


async def test_redirector_template_refuses_pasted_key(authenticated_admin_client, db_session):
    t = await _template(db_session, is_redirector=True)
    pub, _ = _pair("mine")
    r = await authenticated_admin_client.put(f"{API}/{t.id}/ssh-key", json={"public_key": pub})
    assert r.status_code == 400


async def test_non_admin_cannot_download(client, db_session, admin_role):
    """A custom role holding cloud.manage_templates still can't download the private key."""
    from app.models.role import Role
    from app.utils.security import hash_password
    from tests.personal_data_seed import make_user

    role = Role(name="Infra", slug="infra", base_type="sponsor", is_system=False,
                permissions=["cloud.manage_templates"])
    db_session.add(role)
    await db_session.commit()
    user = await make_user(db_session, "infra.ops@example.org", role="sponsor", role_id=role.id,
                           is_active=True, password_hash=hash_password("infra-pass-1"))
    t = await _template(db_session, key=_pair("t"))
    r = await client.post("/api/auth/login", json={"username": user.email, "password": "infra-pass-1"})
    assert r.status_code == 200, r.text
    client.cookies.set("session_token", r.cookies.get("session_token"))
    assert (await client.get(f"{API}/{t.id}/ssh-key")).status_code == 200
    assert (await client.get(f"{API}/{t.id}/ssh-key/private")).status_code == 403


# ─── cloud-init key choice ───────────────────────────────────────────

@pytest.fixture
def captured(monkeypatch):
    seen = {}

    async def fake_save(self, **kw):
        seen.update(kw)
        inst = Instance(name=kw["name"], image_id="ubuntu", provider=kw["provider"], status="ACTIVE",
                        event_id=kw["event_id"], ssh_key_fingerprint=kw.get("ssh_key_fingerprint"))
        self.session.add(inst)
        await self.session.commit()
        return inst

    monkeypatch.setattr(InstanceService, "_create_and_save", fake_save)
    return seen


async def _cloud_init(db):
    c = CloudInitTemplate(name="base", content="ssh_authorized_keys:\n  - {{ssh_public_key}}\n")
    db.add(c)
    await db.commit()
    return c


@pytest.mark.parametrize("with_template_key", [True, False])
async def test_cloud_init_uses_template_key_instead_of_event_key(
    db_session, active_event, event_keys, captured, with_template_key,
):
    ci = await _cloud_init(db_session)
    tkey = _pair("tpl") if with_template_key else None
    t = await _template(db_session, active_event, key=tkey)
    t.cloud_init_template_id = ci.id
    await db_session.commit()

    inst = await InstanceService(db_session).create_from_template(
        template_id=t.id, name="ts1", assigned_to_user_id=None, created_by_user_id=None,
    )
    user_data = captured["user_data"]
    expected = tkey[0] if with_template_key else event_keys[0]
    other = event_keys[0] if with_template_key else None
    assert expected in user_data
    if other:
        assert other not in user_data
    assert inst.ssh_key_fingerprint == public_key_fingerprint(expected)


# ─── redirector key resolution ───────────────────────────────────────

async def test_resolver_prefers_template_key_by_fingerprint(db_session, active_event, event_keys):
    tkey = _pair("tpl")
    t = await _template(db_session, active_event, is_redirector=True, key=tkey)
    inst = await _instance(db_session, template=t, event=active_event,
                           fingerprint=public_key_fingerprint(tkey[0]))
    key = await resolve_for_redirector(db_session, await _redirector(db_session, instance=inst))
    assert key.source == "template" and key.private_key_pem == tkey[1]


async def test_instance_built_before_template_key_keeps_event_key(db_session, active_event, event_keys):
    """Template key added after the instance was built: the event key is what's on it."""
    t = await _template(db_session, active_event, is_redirector=True, key=_pair("tpl"))
    inst = await _instance(db_session, template=t, event=active_event,
                           fingerprint=public_key_fingerprint(event_keys[0]))
    key = await resolve_for_redirector(db_session, await _redirector(db_session, instance=inst))
    assert key.source == "event" and key.private_key_pem == event_keys[1]


async def test_older_event_redirector_uses_its_own_event_key(db_session, active_event, event_keys):
    """Pre-#147 bug: the active event's key was used, so old redirectors broke when a
    new event became active."""
    old_keys = _pair("old")
    old = await _old_event(db_session, old_keys)
    t = await _template(db_session, old, is_redirector=True)
    inst = await _instance(db_session, template=t, event=old)  # legacy: no fingerprint
    key = await resolve_for_redirector(db_session, await _redirector(db_session, instance=inst))
    assert key.private_key_pem == old_keys[1]


async def test_byod_uses_active_event_and_errors_without_key(db_session, active_event):
    r = await _redirector(db_session)
    with pytest.raises(InfraKeyUnavailable):
        await resolve_for_redirector(db_session, r)
    pub, priv = _pair("active")
    active_event.ssh_public_key, active_event.ssh_private_key = pub, priv
    await db_session.commit()
    assert (await resolve_for_redirector(db_session, r)).private_key_pem == priv


async def test_test_connection_route_uses_template_key(
    authenticated_admin_client, db_session, active_event, event_keys, monkeypatch,
):
    tkey = _pair("tpl")
    t = await _template(db_session, active_event, is_redirector=True, key=tkey)
    inst = await _instance(db_session, template=t, event=active_event,
                           fingerprint=public_key_fingerprint(tkey[0]))
    r = await _redirector(db_session, instance=inst)
    used = {}

    async def fake_test(ssh):
        used["pem"] = ssh._private_key_pem
        return {"success": True, "status": "online", "message": "ok", "os_info": {}}

    import app.api.routes.redirectors as routes
    monkeypatch.setattr(routes, "run_test_connection", fake_test)
    resp = await authenticated_admin_client.post(f"/api/redirectors/{r.id}/test-connection")
    assert resp.status_code == 200, resp.text
    assert used["pem"] == tkey[1]


async def test_status_sync_uses_resolver(db_session, active_event, event_keys):
    from app.services.redirector_service import RedirectorService
    from app.tasks.redirector_status_sync import _build_ssh

    tkey = _pair("tpl")
    t = await _template(db_session, active_event, is_redirector=True, key=tkey)
    inst = await _instance(db_session, template=t, event=active_event,
                           fingerprint=public_key_fingerprint(tkey[0]))
    r = await _redirector(db_session, instance=inst)
    ssh = await _build_ssh(RedirectorService(db_session), r, db_session)
    assert ssh is not None
    pem = ssh._private_key_pem
    assert pem == tkey[1]


def test_infra_key_repr_hides_private_key():
    k = infra_key_service.InfraKey("-----BEGIN SECRET-----", "ssh-x AAA", "event", "E")
    assert "SECRET" not in repr(k)
