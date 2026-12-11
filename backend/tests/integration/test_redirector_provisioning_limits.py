"""Redirector provisioning is gated and capped (#128).

POST /api/redirectors/provision-and-register creates a paid VM. Non-admins need:
minor clearance, provisioning open (vpn_available, or test_mode for sponsors),
room under the provider caps, and room under redirector_max_per_user (0 = unlimited).
Admins bypass the availability gate and the per-user cap.

The provider call is never real: InstanceService.create_and_track_instance (only that
method, not the whole class) is replaced by a fake that inserts an Instance row.
Tests assert provider calls and DB state, not just status codes.
"""
import asyncio
import uuid
from datetime import date
from types import SimpleNamespace

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.app_setting import AppSetting
from app.models.audit_log import AuditLog
from app.models.event import EventParticipation
from app.models.instance import Instance
from app.models.instance_template import InstanceTemplate
from app.services.instance_service import InstanceService
from app.utils.provisioning import is_admin, is_sponsor, provisioning_open
from app.utils.security import hash_password
from tests.personal_data_seed import make_user

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

URL = "/api/redirectors/provision-and-register"
PASSWORDS = {"admin": "admin123", "sponsor": "sponsor123", "invitee": "invitee123"}


@pytest.fixture(autouse=True)
def _real_external_calls(monkeypatch):
    monkeypatch.delenv("STAGING_STUB_EXTERNALS", raising=False)


@pytest.fixture
def provider_calls(monkeypatch):
    """Fake provider create: records the call and inserts the instance row."""
    calls = []
    state = {"delay": 0.0}

    async def fake(self, name, provider="openstack", event_id=None,
                   assigned_to_user_id=None, created_by_user_id=None, **kw):
        calls.append({"name": name, "user": created_by_user_id})
        if state["delay"]:
            await asyncio.sleep(state["delay"])
        inst = Instance(
            name=name, image_id="ubuntu-22", provider=provider, status="BUILDING",
            provider_instance_id=f"fake-{uuid.uuid4().hex[:12]}", event_id=event_id,
            assigned_to_user_id=assigned_to_user_id, created_by_user_id=created_by_user_id,
        )
        self.session.add(inst)
        await self.session.flush()
        return inst

    monkeypatch.setattr(InstanceService, "create_and_track_instance", fake)
    return SimpleNamespace(list=calls, state=state)


@pytest_asyncio.fixture
async def event(db_session, active_event):
    active_event.ssh_private_key = "TEST-SSH-PRIVATE-KEY"
    active_event.vpn_available = False
    active_event.test_mode = False
    await db_session.commit()
    return active_event


@pytest_asyncio.fixture
async def template(db_session, event, admin_user):
    t = InstanceTemplate(
        name="Redirector DO", provider="digitalocean", provider_size_slug="s-1vcpu-1gb",
        provider_region="nyc1", image_id="ubuntu-22-04-x64", event_id=event.id,
        created_by_user_id=admin_user.id, is_active=True, is_redirector=True,
    )
    db_session.add(t)
    await db_session.commit()
    return t


async def _as(client, user, password):
    client.cookies.clear()
    r = await client.post("/api/auth/login", json={"username": user.email, "password": password})
    assert r.status_code == 200, r.text
    client.cookies.set("session_token", r.cookies.get("session_token"))
    return client


async def _setting(db, key, value):
    existing = (await db.execute(select(AppSetting).where(AppSetting.key == key))).scalar_one_or_none()
    if existing:
        existing.value = value
    else:
        db.add(AppSetting(key=key, value=value))
    await db.commit()


async def _live_redirectors(db, user_id):
    db.expire_all()
    return (await db.execute(
        select(func.count(Instance.id)).where(
            Instance.created_by_user_id == user_id, Instance.deleted_at.is_(None))
    )).scalar_one()


async def _provision(client, template, name="r1"):
    return await client.post(URL, json={"template_id": template.id, "name": name})


# --------------------------------------------------------------------------- gate

async def test_invitee_refused_before_vpn_available(client, db_session, invitee_user, template,
                                                    provider_calls):
    await _as(client, invitee_user, PASSWORDS["invitee"])
    r = await _provision(client, template)
    assert r.status_code == 403, r.text
    assert "not available yet" in r.json()["detail"]
    assert provider_calls.list == []
    assert await _live_redirectors(db_session, invitee_user.id) == 0


async def test_sponsor_allowed_in_test_mode(client, db_session, sponsor_user, event, template,
                                            provider_calls):
    event.test_mode = True
    await db_session.commit()
    await _as(client, sponsor_user, PASSWORDS["sponsor"])
    r = await _provision(client, template)
    assert r.status_code == 201, r.text
    assert len(provider_calls.list) == 1
    inst = await db_session.get(Instance, r.json()["id"])
    assert inst.instance_template_id == template.id
    assert inst.created_by_user_id == sponsor_user.id


async def test_invitee_refused_in_test_mode(client, db_session, invitee_user, event, template,
                                            provider_calls):
    event.test_mode = True
    await db_session.commit()
    await _as(client, invitee_user, PASSWORDS["invitee"])
    r = await _provision(client, template)
    assert r.status_code == 403, r.text
    assert provider_calls.list == []


async def test_invitee_allowed_once_vpn_available(client, db_session, invitee_user, event, template,
                                                  provider_calls):
    event.vpn_available = True
    await db_session.commit()
    await _as(client, invitee_user, PASSWORDS["invitee"])
    r = await _provision(client, template)
    assert r.status_code == 201, r.text
    assert await _live_redirectors(db_session, invitee_user.id) == 1


async def test_admin_bypasses_gate(client, db_session, admin_user, template, provider_calls):
    await _as(client, admin_user, PASSWORDS["admin"])
    r = await _provision(client, template)
    assert r.status_code == 201, r.text
    assert len(provider_calls.list) == 1


# --------------------------------------------------------------------------- per-user cap

async def test_per_user_cap(client, db_session, invitee_user, event, template, provider_calls):
    event.vpn_available = True
    await _setting(db_session, "redirector_max_per_user", "2")
    await _as(client, invitee_user, PASSWORDS["invitee"])

    assert (await _provision(client, template, "r1")).status_code == 201
    assert (await _provision(client, template, "r2")).status_code == 201
    r = await _provision(client, template, "r3")
    assert r.status_code == 409, r.text
    assert "the limit is 2" in r.json()["detail"]
    assert len(provider_calls.list) == 2
    assert await _live_redirectors(db_session, invitee_user.id) == 2

    # Deleting one frees a slot.
    first = (await db_session.execute(
        select(Instance).where(Instance.created_by_user_id == invitee_user.id).order_by(Instance.id)
    )).scalars().first()
    first.deleted_at = func.now()
    first.status = "DELETED"
    await db_session.commit()
    assert (await _provision(client, template, "r4")).status_code == 201
    assert len(provider_calls.list) == 3


async def test_cap_counts_only_redirector_templates(client, db_session, invitee_user, event, template,
                                                    admin_user, provider_calls):
    event.vpn_available = True
    other = InstanceTemplate(name="Workstation", provider="digitalocean", image_id="ubuntu",
                             event_id=event.id, created_by_user_id=admin_user.id, is_active=True)
    db_session.add(other)
    await db_session.flush()
    db_session.add(Instance(name="ws", image_id="ubuntu", provider="digitalocean", status="ACTIVE",
                            provider_instance_id="ws-1", created_by_user_id=invitee_user.id,
                            instance_template_id=other.id))
    await _setting(db_session, "redirector_max_per_user", "1")
    await _as(client, invitee_user, PASSWORDS["invitee"])
    assert (await _provision(client, template)).status_code == 201


@pytest.mark.parametrize("value", [None, "0", "", "junk"])
async def test_unset_or_zero_cap_is_unlimited(client, db_session, invitee_user, event, template,
                                              provider_calls, value):
    event.vpn_available = True
    await db_session.commit()
    if value is not None:
        await _setting(db_session, "redirector_max_per_user", value)
    await _as(client, invitee_user, PASSWORDS["invitee"])
    for i in range(4):
        assert (await _provision(client, template, f"r{i}")).status_code == 201
    assert len(provider_calls.list) == 4


async def test_admin_exempt_from_per_user_cap(client, db_session, admin_user, template, provider_calls):
    await _setting(db_session, "redirector_max_per_user", "1")
    await _as(client, admin_user, PASSWORDS["admin"])
    assert (await _provision(client, template, "a1")).status_code == 201
    assert (await _provision(client, template, "a2")).status_code == 201


# --------------------------------------------------------------------------- provider cap, event

async def test_provider_cap_applies(client, db_session, invitee_user, event, template, provider_calls):
    event.vpn_available = True
    db_session.add(Instance(name="existing", image_id="x", provider="digitalocean", status="ACTIVE",
                            provider_instance_id="do-existing"))
    await _setting(db_session, "provider_max_instances_digitalocean", "1")
    await _as(client, invitee_user, PASSWORDS["invitee"])
    r = await _provision(client, template)
    assert r.status_code == 409, r.text
    assert "Maximum instances (1) reached for digitalocean" in r.json()["detail"]
    assert provider_calls.list == []


async def test_provider_cap_applies_to_admin(client, db_session, admin_user, template, provider_calls):
    db_session.add(Instance(name="existing", image_id="x", provider="digitalocean", status="ACTIVE",
                            provider_instance_id="do-existing"))
    await _setting(db_session, "provider_max_instances_digitalocean", "1")
    await _as(client, admin_user, PASSWORDS["admin"])
    assert (await _provision(client, template)).status_code == 409
    assert provider_calls.list == []


@pytest.mark.parametrize("change", ["inactive", "archived"])
async def test_template_event_must_be_active(client, db_session, admin_user, event, template,
                                             provider_calls, change):
    if change == "inactive":
        event.is_active = False
    else:
        event.is_archived = True
    await db_session.commit()
    await _as(client, admin_user, PASSWORDS["admin"])
    r = await _provision(client, template)
    assert r.status_code == 422, r.text
    assert provider_calls.list == []


async def test_provider_error_is_500_not_leaked(client, db_session, admin_user, template, monkeypatch):
    async def boom(self, **kw):
        raise RuntimeError("provider exploded: secret-ish detail")
    monkeypatch.setattr(InstanceService, "create_and_track_instance", boom)
    await _as(client, admin_user, PASSWORDS["admin"])
    r = await _provision(client, template)
    assert r.status_code == 500
    assert "secret-ish" not in r.text


async def test_failed_provider_create_releases_vpn_and_answers_500(client, db_session, event, template,
                                                                    admin_user, monkeypatch):
    """The provider raises (#46): the reserved VPN goes back to the event's pool, and
    the route still answers its own 500. Releasing rolls the session back, which
    expires loaded rows, so the error handler must not read ORM attributes."""
    from app.models.vpn import VPNCredential
    from app.services.digitalocean_service import DigitalOceanService

    async def boom(self, *a, **kw):
        raise RuntimeError("provider exploded")

    monkeypatch.setattr(DigitalOceanService, "create_instance", boom)
    event.vpn_available = True
    vpn = VPNCredential(interface_ip="10.250.0.9", ipv4_address="10.250.0.9", private_key="k",
                        endpoint="vpn.example.org:51820", key_type="vpn",
                        assignment_type="INSTANCE_AUTO_ASSIGN", is_available=True,
                        event_id=event.id)
    db_session.add(vpn)
    await db_session.commit()
    vpn_id = vpn.id

    await _as(client, admin_user, PASSWORDS["admin"])
    r = await _provision(client, template)
    assert r.status_code == 500, r.text
    assert r.json()["detail"] == "Failed to provision redirector instance."

    db_session.expire_all()
    row = await db_session.get(VPNCredential, vpn_id)
    assert row.is_available is True and row.assigned_to_instance_id is None
    assert (await db_session.execute(select(func.count(Instance.id)))).scalar_one() == 0


# --------------------------------------------------------------------------- minors, audit

async def test_uncleared_minor_refused(client, db_session, event, template, invitee_role, provider_calls):
    event.vpn_available = True
    minor = await make_user(db_session, "kid@example.org", "Kim", "Kid", role_id=invitee_role.id,
                            password_hash=hash_password("pw-12345"),
                            adult_on=date(date.today().year + 1, date.today().month, 1))
    db_session.add(EventParticipation(user_id=minor.id, event_id=event.id, status="confirmed"))
    await db_session.commit()
    await _as(client, minor, "pw-12345")
    r = await _provision(client, template)
    assert r.status_code == 403, r.text
    assert "guardian" in r.json()["detail"]
    assert provider_calls.list == []


async def test_audit_has_limit_details(client, db_session, invitee_user, event, template, provider_calls):
    event.vpn_available = True
    await _setting(db_session, "redirector_max_per_user", "3")
    await _as(client, invitee_user, PASSWORDS["invitee"])
    r = await _provision(client, template)
    assert r.status_code == 201, r.text
    db_session.expire_all()
    row = (await db_session.execute(
        select(AuditLog).where(AuditLog.action == "REDIRECTOR_INSTANCE_PROVISIONED")
    )).scalar_one()
    assert row.user_id == invitee_user.id
    assert row.details["provider"] == "digitalocean"
    assert row.details["limit"] == 3
    assert row.details["per_user_count_before"] == 0
    assert row.details["instance_id"] == r.json()["id"]


# --------------------------------------------------------------------------- settings endpoint

async def test_settings_round_trip(client, db_session, admin_user):
    await _as(client, admin_user, PASSWORDS["admin"])
    r = await client.get("/api/admin/settings/provider-limits")
    assert r.status_code == 200
    assert r.json()["redirector_max_per_user"] == 0

    r = await client.patch("/api/admin/settings/provider-limits",
                           json={"openstack": 18, "digitalocean": 80, "redirector_max_per_user": 3})
    assert r.status_code == 200, r.text
    assert r.json() == {"openstack": 18, "digitalocean": 80, "redirector_max_per_user": 3}

    # A client that omits the field leaves it alone.
    r = await client.patch("/api/admin/settings/provider-limits",
                           json={"openstack": 18, "digitalocean": 80})
    assert r.status_code == 200
    assert r.json()["redirector_max_per_user"] == 3
    db_session.expire_all()
    stored = (await db_session.execute(
        select(AppSetting.value).where(AppSetting.key == "redirector_max_per_user"))).scalar_one()
    assert stored == "3"

    r = await client.patch("/api/admin/settings/provider-limits",
                           json={"openstack": 0, "digitalocean": 0, "redirector_max_per_user": -1})
    assert r.status_code == 422


async def test_settings_need_admin(client, sponsor_user):
    await _as(client, sponsor_user, PASSWORDS["sponsor"])
    r = await client.patch("/api/admin/settings/provider-limits",
                           json={"openstack": 0, "digitalocean": 0, "redirector_max_per_user": 99})
    assert r.status_code == 403


# --------------------------------------------------------------------------- role helpers

async def test_role_helpers(db_session, sponsor_user, invitee_user, admin_user, sponsor_role, event):
    from sqlalchemy.orm import selectinload
    from app.models.user import User

    async def load(uid):
        db_session.expunge_all()
        return (await db_session.execute(
            select(User).options(selectinload(User.role_obj)).where(User.id == uid))).scalar_one()

    assert is_admin(await load(admin_user.id)) and is_sponsor(await load(admin_user.id))
    assert is_sponsor(await load(sponsor_user.id)) and not is_admin(await load(sponsor_user.id))
    inv = await load(invitee_user.id)
    assert not is_sponsor(inv) and not is_admin(inv)

    # Drift (#52): legacy role says invitee, dynamic role says sponsor -> sponsor.
    inv.role_id = sponsor_role.id
    await db_session.commit()
    drifted = await load(invitee_user.id)
    assert is_sponsor(drifted)

    # Never lazy-loads an unloaded role_obj (would raise MissingGreenlet on async).
    db_session.expunge_all()
    bare = await db_session.get(User, invitee_user.id)
    assert is_sponsor(bare) is False

    event.vpn_available, event.test_mode = False, True
    assert provisioning_open(drifted, event) and not provisioning_open(bare, event)
    event.vpn_available = True
    assert provisioning_open(bare, event)


# --------------------------------------------------------------------------- concurrency (Postgres)

@pytest_asyncio.fixture
async def per_request_client(async_engine, db_session, test_settings):
    """A client whose requests each get their own session, as in production."""
    from app.database import get_db
    from app.main import app
    from app.middleware.csrf import CSRFMiddleware
    from app.utils.encryption import init_encryptor
    from app.api.routes import auth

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


async def test_concurrent_requests_respect_cap(per_request_client, async_engine, db_session,
                                               invitee_user, event, template, provider_calls):
    if async_engine.dialect.name != "postgresql":
        pytest.skip("advisory lock is Postgres-only; run with TEST_DATABASE_URL=postgresql+asyncpg://…")
    event.vpn_available = True
    await _setting(db_session, "redirector_max_per_user", "2")
    db_session.add(Instance(name="pre", image_id="x", provider="digitalocean", status="ACTIVE",
                            provider_instance_id="pre-1", created_by_user_id=invitee_user.id,
                            instance_template_id=template.id))
    await db_session.commit()
    provider_calls.state["delay"] = 0.5

    c = await _as(per_request_client, invitee_user, PASSWORDS["invitee"])
    results = await asyncio.gather(_provision(c, template, "a"), _provision(c, template, "b"))
    codes = sorted(r.status_code for r in results)
    assert codes == [201, 409], [r.text for r in results]
    assert len(provider_calls.list) == 1
    assert await _live_redirectors(db_session, invitee_user.id) == 2
