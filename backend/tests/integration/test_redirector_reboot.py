"""Portal reboot for CyberX-provisioned redirectors (#36).

POST /api/redirectors/{id}/reboot asks the cloud provider (never SSH) to reboot
the redirector's instance. Owner, owner's sponsor and admins may reboot; public
visibility doesn't grant it. Hard power-cycle is admin-only. One reboot per
cooldown window; a provider failure gives the window back.

Only the provider's reboot_instance (or the httpx boundary beneath it) is faked.
Also covers the guard that stops a stream from taking the redirector's SSH port.
"""
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.api.routes.redirectors import REBOOT_COOLDOWN_SECONDS
from app.models.audit_log import AuditLog
from app.models.instance import Instance
from app.models.redirector import Redirector, StreamConfig
from app.services.cloud_provider_protocol import RebootRefused
from app.services.digitalocean_service import DigitalOceanService
from app.services.openstack_service import OpenStackService
from app.utils.security import hash_password
from tests.personal_data_seed import make_user

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _real_external_calls(monkeypatch):
    monkeypatch.delenv("STAGING_STUB_EXTERNALS", raising=False)


@pytest.fixture
def reboots(monkeypatch):
    """Fake reboot_instance on both providers; records (provider, id, hard)."""
    calls, result = [], {"ok": True}

    def make(name):
        async def fake(self, instance_id, hard=False):
            calls.append((name, instance_id, hard))
            if result.get("refuse"):
                raise RebootRefused(result["refuse"])
            return result["ok"]
        return fake

    monkeypatch.setattr(DigitalOceanService, "reboot_instance", make("digitalocean"))
    monkeypatch.setattr(OpenStackService, "reboot_instance", make("openstack"))
    return type("R", (), {"calls": calls, "result": result})


async def _as(client, user, password):
    client.cookies.clear()
    r = await client.post("/api/auth/login", json={"username": user.email, "password": password})
    assert r.status_code == 200, r.text
    client.cookies.set("session_token", r.cookies.get("session_token"))
    return client


async def _redirector(db, owner, *, provider="digitalocean", instance=True, visibility="private",
                      instance_status="ACTIVE", ssh_port=22):
    inst = None
    if instance:
        inst = Instance(name=f"redir-{uuid.uuid4().hex[:8]}", image_id="ubuntu-22", provider=provider,
                        status=instance_status, provider_instance_id=f"prov-{uuid.uuid4().hex[:8]}")
        db.add(inst)
        await db.flush()
    r = Redirector(name=f"r-{uuid.uuid4().hex[:8]}", current_ip="203.0.113.10", ssh_username="root",
                   ssh_port=ssh_port, instance_id=inst.id if inst else None, owner_id=owner.id,
                   status="online", visibility=visibility)
    db.add(r)
    await db.commit()
    return r, inst


async def _fresh(db, redirector_id):
    db.expire_all()
    return (await db.execute(select(Redirector).where(Redirector.id == redirector_id))).scalar_one()


async def _reboot(client, rid, hard=None):
    body = {} if hard is None else {"hard": hard}
    return await client.post(f"/api/redirectors/{rid}/reboot", json=body)


@pytest_asyncio.fixture
async def other_invitee(db_session, invitee_role):
    return await make_user(db_session, "other.participant@example.org", "Other", "Participant",
                           role_id=invitee_role.id, password_hash=hash_password("other-pw-123"))


# --- who may reboot -------------------------------------------------------

async def test_owner_reboots_and_status_audit_cooldown_recorded(client, db_session, invitee_user, reboots):
    r, inst = await _redirector(db_session, invitee_user)
    await _as(client, invitee_user, "invitee123")

    resp = await _reboot(client, r.id)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["success"] is True and body["hard"] is False
    assert body["cooldown_seconds"] == REBOOT_COOLDOWN_SECONDS
    assert reboots.calls == [("digitalocean", inst.provider_instance_id, False)]
    fresh = await _fresh(db_session, r.id)
    assert fresh.status == "unknown"
    assert fresh.last_reboot_at is not None
    audit = (await db_session.execute(
        select(AuditLog).where(AuditLog.action == "REDIRECTOR_REBOOT")
    )).scalars().all()
    assert len(audit) == 1
    assert audit[0].user_id == invitee_user.id
    assert audit[0].details == {"redirector_id": r.id, "instance_id": inst.id,
                                "provider": "digitalocean", "hard": False}


async def test_sponsor_of_owner_can_reboot(client, db_session, invitee_user, sponsor_user, reboots):
    r, inst = await _redirector(db_session, invitee_user, provider="openstack")
    await _as(client, sponsor_user, "sponsor123")

    resp = await _reboot(client, r.id)

    assert resp.status_code == 200, resp.text
    assert reboots.calls == [("openstack", inst.provider_instance_id, False)]


async def test_admin_can_power_cycle(client, db_session, invitee_user, admin_user, reboots):
    r, inst = await _redirector(db_session, invitee_user)
    await _as(client, admin_user, "admin123")

    resp = await _reboot(client, r.id, hard=True)

    assert resp.status_code == 200, resp.text
    assert resp.json()["hard"] is True
    assert reboots.calls == [("digitalocean", inst.provider_instance_id, True)]


async def test_other_participant_refused_even_on_public_redirector(
    client, db_session, invitee_user, other_invitee, reboots
):
    r, _ = await _redirector(db_session, invitee_user, visibility="public")
    await _as(client, other_invitee, "other-pw-123")

    resp = await _reboot(client, r.id)

    assert resp.status_code == 403
    assert reboots.calls == []
    assert (await _fresh(db_session, r.id)).last_reboot_at is None


async def test_owner_cannot_power_cycle(client, db_session, invitee_user, sponsor_user, reboots):
    r, _ = await _redirector(db_session, invitee_user)
    for user, pw in ((invitee_user, "invitee123"), (sponsor_user, "sponsor123")):
        await _as(client, user, pw)
        resp = await _reboot(client, r.id, hard=True)
        assert resp.status_code == 403, user.email
    assert reboots.calls == []


# --- what can be rebooted -------------------------------------------------

async def test_byod_redirector_is_409(client, db_session, invitee_user, reboots):
    r, _ = await _redirector(db_session, invitee_user, instance=False)
    await _as(client, invitee_user, "invitee123")

    resp = await _reboot(client, r.id)

    assert resp.status_code == 409
    assert reboots.calls == []


async def test_deleted_instance_is_409(client, db_session, invitee_user, reboots):
    r, _ = await _redirector(db_session, invitee_user, instance_status="DELETED")
    await _as(client, invitee_user, "invitee123")

    resp = await _reboot(client, r.id)

    assert resp.status_code == 409
    assert reboots.calls == []


# --- cooldown -------------------------------------------------------------

async def test_second_reboot_within_cooldown_is_429(client, db_session, invitee_user, reboots):
    r, _ = await _redirector(db_session, invitee_user)
    await _as(client, invitee_user, "invitee123")

    assert (await _reboot(client, r.id)).status_code == 200
    resp = await _reboot(client, r.id)

    assert resp.status_code == 429
    assert len(reboots.calls) == 1


async def test_reboot_allowed_after_cooldown(client, db_session, invitee_user, reboots):
    r, _ = await _redirector(db_session, invitee_user)
    r.last_reboot_at = datetime.now(timezone.utc) - timedelta(seconds=REBOOT_COOLDOWN_SECONDS + 5)
    await db_session.commit()
    await _as(client, invitee_user, "invitee123")

    assert (await _reboot(client, r.id)).status_code == 200
    assert len(reboots.calls) == 1


async def test_provider_failure_is_502_and_gives_cooldown_back(client, db_session, invitee_user, reboots):
    r, _ = await _redirector(db_session, invitee_user)
    await _as(client, invitee_user, "invitee123")
    reboots.result["ok"] = False

    resp = await _reboot(client, r.id)

    assert resp.status_code == 502
    fresh = await _fresh(db_session, r.id)
    assert fresh.last_reboot_at is None
    assert fresh.status == "online"
    assert (await db_session.execute(
        select(AuditLog).where(AuditLog.action == "REDIRECTOR_REBOOT")
    )).scalars().first() is None

    reboots.result["ok"] = True
    assert (await _reboot(client, r.id)).status_code == 200
    assert len(reboots.calls) == 2


@pytest.mark.parametrize("kind,status,phrase", [
    ("permission", 502, "droplet update scope"),
    ("busy", 409, "still busy"),
    ("not_found", 409, "no longer exists"),
    ("other_environment", 409, "another environment"),
])
async def test_refusal_reason_is_explained_and_gives_cooldown_back(
        client, db_session, invitee_user, reboots, kind, status, phrase):
    r, _ = await _redirector(db_session, invitee_user)
    await _as(client, invitee_user, "invitee123")
    reboots.result["refuse"] = kind

    resp = await _reboot(client, r.id)

    assert resp.status_code == status, resp.text
    assert phrase in resp.json()["detail"]
    assert "Try again shortly" not in resp.json()["detail"]
    assert (await _fresh(db_session, r.id)).last_reboot_at is None


async def test_last_reboot_at_in_api_output(client, db_session, invitee_user, reboots):
    r, _ = await _redirector(db_session, invitee_user)
    await _as(client, invitee_user, "invitee123")
    await _reboot(client, r.id)

    resp = await client.get(f"/api/redirectors/{r.id}")

    assert resp.status_code == 200
    assert resp.json()["last_reboot_at"] is not None


# --- provider calls (httpx boundary) --------------------------------------

@pytest.fixture
def do_service(monkeypatch):
    svc = DigitalOceanService(session=None)
    monkeypatch.setattr(svc.settings, "DO_API_TOKEN", "test-token")
    monkeypatch.setattr(svc.settings, "ENVIRONMENT", "staging")
    return svc


def _droplet(tags):
    return AsyncMock(return_value=httpx.Response(200, json={"droplet": {"id": 1, "tags": tags}}))


@pytest.mark.parametrize("hard,action", [(False, "reboot"), (True, "power_cycle")])
async def test_digitalocean_reboot_action(do_service, hard, action):
    post = AsyncMock(return_value=httpx.Response(201, json={"action": {"id": 9}}))
    with patch.object(httpx.AsyncClient, "get", new=_droplet(["cyberx", "env:staging"])), \
         patch.object(httpx.AsyncClient, "post", new=post):
        assert await do_service.reboot_instance("1", hard=hard) is True
    assert post.call_args.args[0].endswith("/droplets/1/actions")
    assert post.call_args.kwargs["json"] == {"type": action}


async def test_digitalocean_refuses_other_environments_droplet(do_service):
    post = AsyncMock(return_value=httpx.Response(201, json={}))
    with patch.object(httpx.AsyncClient, "get", new=_droplet(["cyberx", "env:production"])), \
         patch.object(httpx.AsyncClient, "post", new=post):
        with pytest.raises(RebootRefused) as e:
            await do_service.reboot_instance("1")
    assert e.value.kind == "other_environment"
    post.assert_not_awaited()


async def test_digitalocean_missing_droplet_is_failure(do_service):
    post = AsyncMock(return_value=httpx.Response(404, json={}))
    with patch.object(httpx.AsyncClient, "get", new=AsyncMock(return_value=httpx.Response(404, json={}))), \
         patch.object(httpx.AsyncClient, "post", new=post):
        with pytest.raises(RebootRefused) as e:
            await do_service.reboot_instance("1")
    assert e.value.kind == "not_found"
    post.assert_not_awaited()


@pytest.mark.parametrize("code,kind", [(403, "permission"), (401, "permission"), (422, "busy"), (404, "not_found")])
async def test_digitalocean_action_refusals_say_why(do_service, code, kind):
    with patch.object(httpx.AsyncClient, "get", new=_droplet(["cyberx", "env:staging"])), \
         patch.object(httpx.AsyncClient, "post", new=AsyncMock(return_value=httpx.Response(code, json={}))):
        with pytest.raises(RebootRefused) as e:
            await do_service.reboot_instance("1")
    assert e.value.kind == kind


async def test_digitalocean_lookup_forbidden_is_permission(do_service):
    post = AsyncMock()
    with patch.object(httpx.AsyncClient, "get", new=AsyncMock(return_value=httpx.Response(403, json={}))), \
         patch.object(httpx.AsyncClient, "post", new=post):
        with pytest.raises(RebootRefused) as e:
            await do_service.reboot_instance("1")
    assert e.value.kind == "permission"
    post.assert_not_awaited()


async def test_digitalocean_unknown_failure_is_false(do_service):
    with patch.object(httpx.AsyncClient, "get", new=_droplet(["cyberx", "env:staging"])), \
         patch.object(httpx.AsyncClient, "post", new=AsyncMock(return_value=httpx.Response(500, json={}))):
        assert await do_service.reboot_instance("1") is False


@pytest.mark.parametrize("hard,kind", [(False, "SOFT"), (True, "HARD")])
async def test_openstack_reboot_action(monkeypatch, hard, kind):
    svc = OpenStackService(session=None)
    monkeypatch.setattr(svc, "_ensure_authenticated", AsyncMock())
    svc._nova_url = "https://nova.example.org/v2.1"
    post = AsyncMock(return_value=httpx.Response(202))
    with patch.object(httpx.AsyncClient, "post", new=post):
        assert await svc.reboot_instance("abc", hard=hard) is True
    assert post.call_args.args[0] == "https://nova.example.org/v2.1/servers/abc/action"
    assert post.call_args.kwargs["json"] == {"reboot": {"type": kind}}


@pytest.mark.parametrize("code,kind", [(409, "busy"), (403, "permission"), (401, "permission"), (404, "not_found")])
async def test_openstack_refusals_say_why(monkeypatch, code, kind):
    svc = OpenStackService(session=None)
    monkeypatch.setattr(svc, "_ensure_authenticated", AsyncMock())
    svc._nova_url = "https://nova.example.org/v2.1"
    with patch.object(httpx.AsyncClient, "post", new=AsyncMock(return_value=httpx.Response(code))):
        with pytest.raises(RebootRefused) as e:
            await svc.reboot_instance("abc")
    assert e.value.kind == kind


async def test_openstack_unknown_failure_is_false(monkeypatch):
    svc = OpenStackService(session=None)
    monkeypatch.setattr(svc, "_ensure_authenticated", AsyncMock())
    svc._nova_url = "https://nova.example.org/v2.1"
    with patch.object(httpx.AsyncClient, "post", new=AsyncMock(return_value=httpx.Response(500))):
        assert await svc.reboot_instance("abc") is False


async def test_stubbed_externals_short_circuit(monkeypatch, do_service):
    monkeypatch.setenv("STAGING_STUB_EXTERNALS", "true")
    get = AsyncMock()
    with patch.object(httpx.AsyncClient, "get", new=get):
        assert await do_service.reboot_instance("1") is True
    get.assert_not_awaited()


# --- streams can't take the SSH port --------------------------------------

def _stream_body(port):
    return {"name": f"s{port}", "protocol": "tcp", "listen_port": port,
            "cs_ip": "10.0.0.5", "cs_port": 443}


async def test_stream_on_ssh_port_rejected(client, db_session, invitee_user):
    r, _ = await _redirector(db_session, invitee_user, ssh_port=2222)
    await _as(client, invitee_user, "invitee123")

    resp = await client.post(f"/api/redirectors/{r.id}/streams", json=_stream_body(2222))
    assert resp.status_code == 422
    assert "SSH port" in resp.json()["detail"]

    ok = await client.post(f"/api/redirectors/{r.id}/streams", json=_stream_body(443))
    assert ok.status_code == 201, ok.text
    moved = await client.put(f"/api/redirectors/{r.id}/streams/{ok.json()['id']}",
                             json={"listen_port": 2222})
    assert moved.status_code == 422
    db_session.expire_all()
    ports = (await db_session.execute(
        select(StreamConfig.listen_port).where(StreamConfig.redirector_id == r.id)
    )).scalars().all()
    assert ports == [443]


async def test_ssh_port_change_onto_stream_port_rejected(client, db_session, invitee_user):
    r, _ = await _redirector(db_session, invitee_user)
    await _as(client, invitee_user, "invitee123")
    assert (await client.post(f"/api/redirectors/{r.id}/streams", json=_stream_body(8443))).status_code == 201

    resp = await client.put(f"/api/redirectors/{r.id}", json={"ssh_port": 8443})

    assert resp.status_code == 422
    assert (await _fresh(db_session, r.id)).ssh_port == 22
    assert (await client.put(f"/api/redirectors/{r.id}", json={"ssh_port": 2200})).status_code == 200
