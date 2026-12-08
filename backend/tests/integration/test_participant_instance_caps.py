"""Per-template instance caps and test-mode sponsor provisioning (#35).

- InstanceTemplate.max_instances (NULL/0 = no limit) is enforced on every template
  path (participant self-service and redirectors) along with the provider caps,
  under a per-template advisory lock (Postgres).
- While the event is in test mode, sponsors may list and provision templates
  before vpn_available, and still get a VPN (test_mode_rehearsal).

The provider is never called: only InstanceService.create_and_track_instance is
replaced (never the whole class). Tests assert provider calls and DB state.
"""
import asyncio
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.app_setting import AppSetting
from app.models.audit_log import AuditLog
from app.models.instance import Instance
from app.models.instance_template import InstanceTemplate
from app.models.vpn import VPNCredential
from app.services.instance_service import InstanceService
from app.services.instance_template_service import InstanceTemplateService
from app.utils.provisioning import ProvisioningBusy, provision_lock
from app.utils.security import hash_password
from tests.personal_data_seed import make_user

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

PROVISION = "/api/participants/instances"
AVAILABLE = "/api/participants/available-templates"
PASSWORDS = {"admin": "admin123", "sponsor": "sponsor123", "invitee": "invitee123"}


@pytest.fixture(autouse=True)
def _real_external_calls(monkeypatch):
    monkeypatch.delenv("STAGING_STUB_EXTERNALS", raising=False)


@pytest.fixture
def provider(monkeypatch):
    """Fake provider create: records kwargs and inserts the instance row."""
    calls, state = [], {"delay": 0.0}

    async def fake(self, name, provider="openstack", event_id=None, assigned_to_user_id=None,
                   created_by_user_id=None, test_mode_rehearsal=False, **kw):
        calls.append({"name": name, "user": created_by_user_id, "rehearsal": test_mode_rehearsal})
        if state["delay"]:
            await asyncio.sleep(state["delay"])
        inst = Instance(
            name=name, image_id="ubuntu", provider=provider, status="ACTIVE",
            provider_instance_id=f"fake-{uuid.uuid4().hex[:12]}", event_id=event_id,
            assigned_to_user_id=assigned_to_user_id, created_by_user_id=created_by_user_id,
        )
        self.session.add(inst)
        await self.session.flush()
        return inst

    monkeypatch.setattr(InstanceService, "create_and_track_instance", fake)
    return SimpleNamespace(calls=calls, state=state)


@pytest_asyncio.fixture
async def event(db_session, active_event):
    active_event.vpn_available = False
    active_event.test_mode = False
    active_event.ssh_private_key = "TEST-SSH-PRIVATE-KEY"
    await db_session.commit()
    return active_event


async def _template(db, event, creator, name="Kali", max_instances=None, provider="digitalocean",
                    is_redirector=False):
    t = InstanceTemplate(
        name=name, provider=provider, provider_size_slug="s-1vcpu-1gb", provider_region="nyc1",
        image_id="ubuntu-22-04-x64", event_id=event.id if event else None,
        created_by_user_id=creator.id, is_active=True, max_instances=max_instances,
        is_redirector=is_redirector,
    )
    db.add(t)
    await db.commit()
    return t


async def _live(db, template, n, owner, deleted=False):
    for _ in range(n):
        db.add(Instance(
            name="pre", image_id="x", provider=template.provider, status="ACTIVE",
            provider_instance_id=f"pre-{uuid.uuid4().hex[:10]}", created_by_user_id=owner.id,
            instance_template_id=template.id, deleted_at=func.now() if deleted else None,
        ))
    await db.commit()


async def _as(client, user, password):
    client.cookies.clear()
    r = await client.post("/api/auth/login", json={"username": user.email, "password": password})
    assert r.status_code == 200, r.text
    client.cookies.set("session_token", r.cookies.get("session_token"))
    return client


async def _setting(db, key, value):
    row = (await db.execute(select(AppSetting).where(AppSetting.key == key))).scalar_one_or_none()
    if row:
        row.value = value
    else:
        db.add(AppSetting(key=key, value=value))
    await db.commit()


async def _count(db, template):
    template_id = template.id  # read before expiring (a lazy refresh would fail on async)
    db.expire_all()
    return (await db.execute(select(func.count(Instance.id)).where(
        Instance.instance_template_id == template_id, Instance.deleted_at.is_(None)))).scalar_one()


async def _provision(client, template, name="box"):
    return await client.post(PROVISION, json={"template_id": template.id, "name": name})


# --------------------------------------------------------------------------- test-mode rehearsal

async def test_invitee_refused_in_test_mode(client, db_session, event, invitee_user, admin_user, provider):
    event.test_mode = True
    await db_session.commit()
    t = await _template(db_session, event, admin_user)
    await _as(client, invitee_user, PASSWORDS["invitee"])
    assert (await client.get(AVAILABLE)).json() == []
    r = await _provision(client, t)
    assert r.status_code == 403, r.text
    assert "not available yet" in r.json()["detail"]
    assert provider.calls == []


async def test_sponsor_rehearses_in_test_mode(client, db_session, event, sponsor_user, admin_user, provider):
    event.test_mode = True
    await db_session.commit()
    t = await _template(db_session, event, admin_user, max_instances=3)
    await _live(db_session, t, 1, admin_user)
    await _as(client, sponsor_user, PASSWORDS["sponsor"])

    listed = (await client.get(AVAILABLE)).json()
    assert [(x["id"], x["max_instances"], x["current_instance_count"]) for x in listed] == [(t.id, 3, 1)]

    r = await _provision(client, t)
    assert r.status_code == 201, r.text
    assert provider.calls[-1]["rehearsal"] is True
    db_session.expire_all()
    audit = (await db_session.execute(
        select(AuditLog).where(AuditLog.user_id == sponsor_user.id, AuditLog.action == "INSTANCE_CREATE")
    )).scalars().all()
    assert len(audit) == 1 and audit[0].details.get("test_mode_rehearsal") is True


async def test_sponsor_refused_when_both_flags_off(client, db_session, event, sponsor_user, admin_user, provider):
    t = await _template(db_session, event, admin_user)
    await _as(client, sponsor_user, PASSWORDS["sponsor"])
    assert (await client.get(AVAILABLE)).json() == []
    assert (await _provision(client, t)).status_code == 403
    assert provider.calls == []


@pytest.mark.parametrize("who", ["invitee", "sponsor"])
async def test_everyone_once_vpn_available(client, db_session, event, sponsor_user, invitee_user,
                                           admin_user, provider, who):
    event.vpn_available = True
    event.test_mode = True  # rehearsal flag stays off once the VPN is open
    await db_session.commit()
    t = await _template(db_session, event, admin_user)
    user = {"invitee": invitee_user, "sponsor": sponsor_user}[who]
    await _as(client, user, PASSWORDS[who])
    r = await _provision(client, t)
    assert r.status_code == 201, r.text
    assert provider.calls[-1]["rehearsal"] is False
    db_session.expire_all()
    audit = (await db_session.execute(
        select(AuditLog).where(AuditLog.user_id == user.id, AuditLog.action == "INSTANCE_CREATE"))).scalar_one()
    assert "test_mode_rehearsal" not in audit.details


async def test_drifted_sponsor_role_passes_in_test_mode(client, db_session, event, sponsor_role,
                                                        admin_user, provider):
    """Legacy role says invitee, dynamic role is sponsor (#52 drift): treated as sponsor."""
    event.test_mode = True
    await db_session.commit()
    t = await _template(db_session, event, admin_user)
    u = await make_user(db_session, "drift@example.org", role="invitee", role_id=sponsor_role.id,
                        password_hash=hash_password("pw-12345"), is_active=True)
    await _as(client, u, "pw-12345")
    assert (await _provision(client, t)).status_code == 201


async def test_vpn_route_uses_same_rule(client, db_session, event, sponsor_role, provider):
    """VPN requests accept the drifted sponsor too (shared provisioning_open)."""
    event.test_mode = True
    await db_session.commit()
    u = await make_user(db_session, "drift@example.org", role="invitee", role_id=sponsor_role.id,
                        password_hash=hash_password("pw-12345"), is_active=True)
    await _as(client, u, "pw-12345")
    r = await client.post("/api/vpn/request", json={"count": 1})
    assert r.status_code != 403, r.text


# --------------------------------------------------------------------------- VPN assignment (service)

async def _auto_vpn(db, event_id):
    db.add(VPNCredential(interface_ip="10.9.0.2", ipv4_address="10.9.0.2", private_key="k",
                         endpoint="vpn.example.org:51820", key_type="cyber",
                         assignment_type="INSTANCE_AUTO_ASSIGN", is_available=True,
                         event_id=event_id))
    await db.commit()


@pytest.mark.parametrize("vpn_available,test_mode,rehearsal,assigned", [
    (False, True, True, True),     # sponsor rehearsal in test mode: VPN assigned
    (False, False, True, False),   # stale rehearsal flag after test mode ended: no VPN
    (False, True, False, False),   # not a rehearsal: no VPN before vpn_available
    (True, False, False, True),    # normal: VPN assigned
])
async def test_assign_vpn_rules(db_session, event, vpn_available, test_mode, rehearsal, assigned):
    event.vpn_available, event.test_mode = vpn_available, test_mode
    await db_session.commit()
    await _auto_vpn(db_session, event.id)
    data = await InstanceService(db_session)._assign_vpn_if_enabled(
        event_id=event.id, name="box", template_id=None, user_data="#cloud-config",
        test_mode_rehearsal=rehearsal,
    )
    assert (data is not None) is assigned


# --------------------------------------------------------------------------- template cap

async def test_template_cap(client, db_session, event, invitee_user, admin_user, provider):
    event.vpn_available = True
    await db_session.commit()
    t = await _template(db_session, event, admin_user, name="Capped", max_instances=2)
    await _live(db_session, t, 2, admin_user)
    await _live(db_session, t, 3, admin_user, deleted=True)  # deleted rows don't count
    await _as(client, invitee_user, PASSWORDS["invitee"])

    r = await _provision(client, t)
    assert r.status_code == 409, r.text
    assert "Template 'Capped' is at its limit of 2 instances" in r.json()["detail"]
    assert provider.calls == []

    listed = (await client.get(AVAILABLE)).json()
    assert listed[0]["current_instance_count"] == 2

    # Free a slot.
    row = (await db_session.execute(select(Instance).where(
        Instance.instance_template_id == t.id, Instance.deleted_at.is_(None)))).scalars().first()
    row.deleted_at = func.now()
    await db_session.commit()
    assert (await _provision(client, t)).status_code == 201
    assert await _count(db_session, t) == 2


@pytest.mark.parametrize("cap", [None, 0])
async def test_no_template_cap(client, db_session, event, invitee_user, admin_user, provider, cap):
    event.vpn_available = True
    await db_session.commit()
    t = await _template(db_session, event, admin_user, max_instances=cap)
    await _live(db_session, t, 5, admin_user)
    await _as(client, invitee_user, PASSWORDS["invitee"])
    assert (await _provision(client, t)).status_code == 201


async def test_template_and_provider_caps_together(client, db_session, event, invitee_user, admin_user,
                                                   provider):
    event.vpn_available = True
    await db_session.commit()
    a = await _template(db_session, event, admin_user, name="A", max_instances=2)
    b = await _template(db_session, event, admin_user, name="B", max_instances=3)
    await _setting(db_session, "provider_max_instances_digitalocean", "4")
    await _as(client, invitee_user, PASSWORDS["invitee"])

    assert [(await _provision(client, a, f"a{i}")).status_code for i in range(3)] == [201, 201, 409]
    codes = [(await _provision(client, b, f"b{i}")) for i in range(3)]
    assert [r.status_code for r in codes] == [201, 201, 409]
    assert "Maximum instances (4) reached for digitalocean" in codes[2].json()["detail"]
    assert len(provider.calls) == 4


async def test_provider_cap_without_template_cap(client, db_session, event, invitee_user, admin_user,
                                                 provider):
    event.vpn_available = True
    await db_session.commit()
    t = await _template(db_session, event, admin_user)
    await _live(db_session, t, 1, admin_user)
    await _setting(db_session, "provider_max_instances_digitalocean", "1")
    await _as(client, invitee_user, PASSWORDS["invitee"])
    r = await _provision(client, t)
    assert r.status_code == 409 and "Maximum instances (1)" in r.json()["detail"]


async def test_template_cap_applies_to_admin_redirectors(client, db_session, event, admin_user, provider):
    t = await _template(db_session, event, admin_user, name="Redir", max_instances=1, is_redirector=True)
    await _live(db_session, t, 1, admin_user)
    await _as(client, admin_user, PASSWORDS["admin"])
    r = await client.post("/api/redirectors/provision-and-register", json={"template_id": t.id, "name": "r"})
    assert r.status_code == 409, r.text
    assert "Template 'Redir' is at its limit of 1" in r.json()["detail"]
    assert provider.calls == []


async def test_detached_template_is_400(client, db_session, event, invitee_user, admin_user, provider):
    event.vpn_available = True
    await db_session.commit()
    t = await _template(db_session, None, admin_user)
    await _as(client, invitee_user, PASSWORDS["invitee"])
    r = await _provision(client, t)
    assert r.status_code == 400, r.text
    assert "not assigned to an event" in r.json()["detail"]
    ok, reason = await InstanceTemplateService(db_session).check_can_provision(t.id)
    assert (ok, reason) == (False, "Template is not assigned to an event")


async def test_check_can_provision_order(db_session, event, admin_user):
    """Template cap is reported before the provider cap."""
    t = await _template(db_session, event, admin_user, name="T", max_instances=1)
    await _live(db_session, t, 1, admin_user)
    await _setting(db_session, "provider_max_instances_digitalocean", "1")
    svc = InstanceTemplateService(db_session)
    ok, reason = await svc.check_can_provision(t.id)
    assert not ok and reason.startswith("Template 'T' is at its limit")
    t.max_instances = None
    await db_session.commit()
    ok, reason = await svc.check_can_provision(t.id)
    assert not ok and reason.startswith("Maximum instances (1) reached")
    assert await svc.get_instance_counts([t.id, 999999]) == {t.id: 1, 999999: 0}


# --------------------------------------------------------------------------- admin template API

async def test_admin_template_api(client, db_session, event, admin_user):
    await _as(client, admin_user, PASSWORDS["admin"])
    r = await client.post("/api/admin/instance-templates", json={
        "name": "New", "provider": "digitalocean", "image_id": "ubuntu", "event_id": event.id,
        "max_instances": 5, "is_redirector": True, "ssh_username": "ops"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["max_instances"], body["is_redirector"], body["ssh_username"]) == (5, True, "ops")
    tid = body["id"]

    r = await client.get(f"/api/admin/instance-templates/{tid}")
    assert r.json()["current_instance_count"] == 0

    r = await client.patch(f"/api/admin/instance-templates/{tid}", json={"max_instances": None})
    assert r.status_code == 200 and r.json()["max_instances"] is None

    r = await client.patch(f"/api/admin/instance-templates/{tid}", json={"max_instances": -1})
    assert r.status_code == 422

    t = await db_session.get(InstanceTemplate, tid)
    await _live(db_session, t, 2, admin_user)
    items = (await client.get("/api/admin/instance-templates")).json()["items"]
    assert {i["id"]: i["current_instance_count"] for i in items}[tid] == 2


# --------------------------------------------------------------------------- concurrency (Postgres)

async def test_provision_lock_times_out(async_engine, db_session):
    if async_engine.dialect.name != "postgresql":
        pytest.skip("advisory lock is Postgres-only")
    async with provision_lock(db_session, 35001, 4242):
        with pytest.raises(ProvisioningBusy):
            async with provision_lock(db_session, 35001, 4242, wait_seconds=0.5):
                pass
    async with provision_lock(db_session, 35001, 4242, wait_seconds=0.5):
        pass  # released


@pytest_asyncio.fixture
async def per_request_client(async_engine, db_session, test_settings):
    """A client whose requests each get their own session, as in production."""
    from app.api.routes import auth
    from app.database import get_db
    from app.main import app
    from app.middleware.csrf import CSRFMiddleware
    from app.utils.encryption import init_encryptor

    init_encryptor(test_settings.ENCRYPTION_KEY)
    auth._rate_limit_cache.clear()
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False,
                                 autocommit=False, autoflush=False)

    async def _get():
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db] = _get
    original = CSRFMiddleware._is_exempt
    CSRFMiddleware._is_exempt = lambda self, path: True
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False),
                           base_url="http://test") as c:
        yield c
    CSRFMiddleware._is_exempt = original
    app.dependency_overrides.clear()


async def test_concurrent_requests_respect_template_cap(per_request_client, async_engine, db_session,
                                                        event, invitee_user, sponsor_user, admin_user,
                                                        provider):
    if async_engine.dialect.name != "postgresql":
        pytest.skip("advisory lock is Postgres-only; run with TEST_DATABASE_URL=postgresql+asyncpg://…")
    event.vpn_available = True
    await db_session.commit()
    t = await _template(db_session, event, admin_user, max_instances=2)
    await _live(db_session, t, 1, admin_user)
    provider.state["delay"] = 0.5

    # Two different users, so only the template lock can serialise them.
    async def token(user, password):
        r = await per_request_client.post("/api/auth/login",
                                          json={"username": user.email, "password": password})
        assert r.status_code == 200, r.text
        per_request_client.cookies.clear()
        return r.cookies.get("session_token")

    cookie_a = await token(invitee_user, PASSWORDS["invitee"])
    cookie_b = await token(sponsor_user, PASSWORDS["sponsor"])

    async def go(cookie, name):
        return await per_request_client.post(PROVISION, json={"template_id": t.id, "name": name},
                                             headers={"Cookie": f"session_token={cookie}"})

    results = await asyncio.gather(go(cookie_a, "a"), go(cookie_b, "b"))
    assert sorted(r.status_code for r in results) == [201, 409], [r.text for r in results]
    assert len(provider.calls) == 1
    assert await _count(db_session, t) == 2
