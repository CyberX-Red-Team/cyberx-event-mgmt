"""Event-scoped VPN pools (#46, PR 1).

Every VPN credential belongs to one event (``event_id``); assignment only draws
from that event's pool, and unscoped (NULL) rows are never assigned. Covers:

1. service assignment paths (user and instance) stay inside the event's pool;
2. admin/participant routes draw from the active event, 409 without one;
3. instance paths (template on an inactive event, OpenStack bulk path, agent
   VPN cycling) use the instance's event;
4. a failed instance creation releases its reserved VPN to the same pool;
5. imports stamp the chosen event;
6. the attribute-unscoped action;
7. the event/unscoped list and stats filters;
12. (Postgres only) concurrent requests get disjoint rows from the right pool.

Cloud providers and R2 are never called: only specific methods are patched
(``DigitalOceanService.create_instance``,
``OpenStackService.create_instance_on_openstack``, ``R2Client.from_settings``),
never a whole class.
"""
import asyncio
import io
import itertools
import uuid
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.audit_log import AuditLog
from app.models.event import Event, generate_slug
from app.models.instance import Instance
from app.models.instance_template import InstanceTemplate
from app.models.vpn import VPNCredential
from app.models.vpn_import_job import VPNImportJob, VPNImportJobStatus
from app.services.agent_service import AgentService
from app.services.digitalocean_service import DigitalOceanService
from app.services.instance_service import InstanceService
from app.services.openstack_service import OpenStackService
from app.services.vpn_import_service import VPNImportService
from app.services.vpn_service import VPNEventError, VPNService
from app.utils.r2_client import R2Client

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

USER = "USER_REQUESTABLE"
AUTO = "INSTANCE_AUTO_ASSIGN"
RESERVED = "RESERVED"


# --------------------------------------------------------------------------- fixtures

@pytest.fixture
def mock_r2(monkeypatch):
    """In-memory R2 at the client boundary."""
    storage: dict[str, bytes] = {}

    class _FakeR2:
        bucket = "test-bucket"

        def put_object(self, key, data, content_type=None):
            storage[key] = bytes(data)
            return True

        def get_object(self, key):
            return storage.get(key)

        def delete_object(self, key):
            storage.pop(key, None)
            return True

    monkeypatch.setattr(R2Client, "from_settings", classmethod(lambda cls: _FakeR2()))
    return storage


_ip_counter = itertools.count()


def _vpn(event_id, assignment_type, **kw):
    n = 2 + next(_ip_counter) % 240
    return VPNCredential(
        interface_ip=f"10.250.0.{n}/32", ipv4_address=f"10.250.0.{n}",
        private_key=f"key-{uuid.uuid4().hex}", endpoint="vpn.example.org:51820",
        key_type="vpn", assignment_type=assignment_type, is_available=True,
        event_id=event_id, **kw,
    )


async def _make_event(db, name, year, *, active=False, vpn_available=True, archived=False):
    e = Event(
        name=name, slug=generate_slug(name), year=year,
        start_date=datetime.now(timezone.utc) + timedelta(days=30),
        end_date=datetime.now(timezone.utc) + timedelta(days=37),
        is_active=active, vpn_available=vpn_available, is_archived=archived,
        test_mode=False, terms_version="1.0",
    )
    db.add(e)
    await db.commit()
    return e


class Pools:
    """Ids of the two events' pools and the unscoped rows."""

    def __init__(self):
        self.a = self.b = None
        self.ids: dict[tuple, list[int]] = {}

    def of(self, event, assignment_type):
        return self.ids[(event, assignment_type)]


@pytest_asyncio.fixture
async def pools(db_session: AsyncSession, active_event) -> Pools:
    """Event A (active, VPN open) and B (inactive), with pools of each type,
    plus unscoped (NULL) rows of each type."""
    active_event.vpn_available = True
    await db_session.commit()
    b = await _make_event(db_session, "Next CyberX 2027", 2027, vpn_available=True)
    p = Pools()
    p.a, p.b = active_event.id, b.id
    layout = {USER: 3, AUTO: 2, RESERVED: 1}
    for key, event_id in (("A", p.a), ("B", p.b), ("NULL", None)):
        for atype, n in layout.items():
            rows = [_vpn(event_id, atype) for _ in range(n)]
            db_session.add_all(rows)
            await db_session.flush()
            p.ids[(key, atype)] = [r.id for r in rows]
    await db_session.commit()
    return p


async def _rows(db, ids=None, **where):
    db.expire_all()
    q = select(VPNCredential)
    if ids is not None:
        q = q.where(VPNCredential.id.in_(ids))
    for k, v in where.items():
        q = q.where(getattr(VPNCredential, k) == v)
    return list((await db.execute(q.order_by(VPNCredential.id))).scalars().all())


async def _login(client, user, password):
    client.cookies.clear()
    r = await client.post("/api/auth/login", json={"username": user.email, "password": password})
    assert r.status_code == 200, r.text
    client.cookies.set("session_token", r.cookies.get("session_token"))
    return client


# --------------------------------------------------------------------------- 1. service assignment

async def test_request_vpns_only_from_event_pool(db_session, pools, invitee_user):
    invitee_id = invitee_user.id
    svc = VPNService(db_session)
    count, _, vpns = await svc.request_vpns(invitee_id, 25, event_id=pools.a)
    assert count == 3
    assert sorted(v.id for v in vpns) == pools.of("A", USER)

    # Only B and NULL rows left: A's pool is empty.
    count, msg, vpns = await svc.request_vpns(invitee_id, 25, event_id=pools.a)
    assert (count, vpns) == (0, [])
    for row in await _rows(db_session, pools.of("B", USER) + pools.of("NULL", USER)):
        assert row.is_available is True
        assert row.assigned_to_user_id is None


async def test_assign_vpn_and_bulk_assign_scoped(db_session, pools, invitee_user, sponsor_user):
    invitee_id, sponsor_id = invitee_user.id, sponsor_user.id
    svc = VPNService(db_session)
    ok, _, vpn = await svc.assign_vpn(invitee_id, event_id=pools.b)
    assert ok and vpn.event_id == pools.b and vpn.id in pools.of("B", USER)

    success, failed, _ = await svc.bulk_assign([invitee_id, sponsor_id], event_id=pools.b)
    assert (success, failed) == (2, [])
    # B's three user rows are used up; A and NULL untouched.
    assert all(not r.is_available for r in await _rows(db_session, pools.of("B", USER)))
    assert all(r.is_available for r in await _rows(db_session, pools.of("A", USER)))
    ok, _, vpn = await svc.assign_vpn(invitee_id, event_id=pools.b)
    assert (ok, vpn) == (False, None)


async def test_missing_event_never_matches_null_rows(db_session, pools, invitee_user):
    """event_id=None must not compile to IS NULL and hand out unscoped rows."""
    invitee_id = invitee_user.id
    svc = VPNService(db_session)
    assert (await svc.request_vpns(invitee_id, 5, event_id=None))[0] == 0
    assert (await svc.assign_vpn(invitee_id, event_id=None))[0] is False
    assert (await svc.assign_vpn_to_instance(0, event_id=None))[0] is False
    assert await svc.get_available_count(event_id=None) == 0
    assert await svc.get_available_instance_vpn_count(event_id=None) == 0


async def test_event_id_is_a_required_keyword(db_session, pools, invitee_user):
    svc = VPNService(db_session)
    with pytest.raises(TypeError):
        await svc.request_vpns(invitee_user.id, 1)
    with pytest.raises(TypeError):
        await svc.assign_vpn_to_instance(0)


async def test_assign_vpn_to_instance_scoped(db_session, pools):
    svc = VPNService(db_session)
    got = []
    for _ in range(2):
        ok, _, vpn = await svc.assign_vpn_to_instance(0, event_id=pools.a)
        assert ok
        got.append(vpn.id)
    assert sorted(got) == pools.of("A", AUTO)
    ok, _, vpn = await svc.assign_vpn_to_instance(0, event_id=pools.a)
    assert (ok, vpn) == (False, None)  # B and NULL auto rows exist but aren't A's
    assert await svc.get_available_instance_vpn_count(event_id=pools.b) == 2


async def test_available_counts_per_event(db_session, pools):
    svc = VPNService(db_session)
    assert await svc.get_available_count(event_id=pools.a) == 3
    assert await svc.get_available_instance_vpn_count(event_id=pools.a) == 2


# --------------------------------------------------------------------------- 2. routes

async def test_participant_request_route_uses_active_event(client, db_session, pools, invitee_user):
    invitee_id = invitee_user.id
    await _login(client, invitee_user, "invitee123")
    r = await client.post("/api/vpn/request", json={"count": 25})
    assert r.status_code == 200, r.text
    assert r.json()["assigned_count"] == 3
    rows = await _rows(db_session, assigned_to_user_id=invitee_id)
    assert sorted(r.id for r in rows) == pools.of("A", USER)


async def test_admin_assign_route_uses_active_event(client, db_session, pools, admin_user, invitee_user):
    invitee_id = invitee_user.id
    await _login(client, admin_user, "admin123")
    r = await client.post("/api/vpn/assign", json={"participant_id": invitee_id, "count": 10})
    assert r.status_code == 200, r.text
    assert r.json()["assigned_count"] == 3
    rows = await _rows(db_session, assigned_to_user_id=invitee_id)
    assert {r.event_id for r in rows} == {pools.a}


async def test_admin_bulk_assign_route_uses_active_event(client, db_session, pools, admin_user,
                                                         invitee_user, sponsor_user):
    ids = [invitee_user.id, sponsor_user.id]
    await _login(client, admin_user, "admin123")
    r = await client.post("/api/vpn/bulk-assign",
                          json={"participant_ids": ids, "count_per_participant": 2})
    assert r.status_code == 200, r.text
    assert r.json()["assigned_count"] == 3  # A has only 3 user rows
    db_session.expire_all()
    assigned = (await db_session.execute(
        select(VPNCredential.event_id).where(VPNCredential.assigned_to_user_id.in_(ids))
    )).scalars().all()
    assert len(assigned) == 3 and set(assigned) == {pools.a}


@pytest.mark.parametrize("path,body", [
    ("/api/vpn/assign", lambda uid: {"participant_id": uid, "count": 1}),
    ("/api/vpn/bulk-assign", lambda uid: {"participant_ids": [uid]}),
])
async def test_admin_assign_routes_409_without_active_event(client, db_session, pools, admin_user,
                                                            invitee_user, path, body):
    invitee_id = invitee_user.id
    a = await db_session.get(Event, pools.a)
    a.is_active = False
    await db_session.commit()
    await _login(client, admin_user, "admin123")
    r = await client.post(path, json=body(invitee_id))
    assert r.status_code == 409, r.text
    assert "VPN pools are per event" in r.json()["detail"]
    assert await _rows(db_session, assigned_to_user_id=invitee_id) == []


async def test_available_count_route(client, db_session, pools, invitee_user):
    await _login(client, invitee_user, "invitee123")
    r = await client.get("/api/vpn/available-count")
    assert r.json() == {"available_count": 3}
    a = await db_session.get(Event, pools.a)
    a.is_active = False
    await db_session.commit()
    r = await client.get("/api/vpn/available-count")
    assert r.json() == {"available_count": 0}


# --------------------------------------------------------------------------- 3 + 4. instance paths

@pytest.fixture
def do_create(monkeypatch):
    """Patch only DigitalOceanService.create_instance. mode: ok | none | raise."""
    state = {"mode": "ok", "calls": 0}

    async def fake(self, name, size, image, region=None, network=None, key_name=None, user_data=None):
        state["calls"] += 1
        if state["mode"] == "raise":
            raise RuntimeError("provider exploded")
        if state["mode"] == "none":
            return None
        return {"id": 1000 + state["calls"], "status": "new", "networks": {"v4": []}}

    monkeypatch.setattr(DigitalOceanService, "create_instance", fake)
    return state


async def _do_template(db, event_id, creator_id):
    t = InstanceTemplate(
        name=f"T-{uuid.uuid4().hex[:6]}", provider="digitalocean",
        provider_size_slug="s-1vcpu-1gb", provider_region="nyc1", image_id="ubuntu-22-04-x64",
        event_id=event_id, created_by_user_id=creator_id, is_active=True,
    )
    db.add(t)
    await db.commit()
    return t


async def test_template_on_inactive_event_gets_its_pool(db_session, pools, admin_user, do_create):
    t = await _do_template(db_session, pools.b, admin_user.id)
    inst = await InstanceService(db_session).create_from_template(
        template_id=t.id, name="box-b", assigned_to_user_id=admin_user.id,
        created_by_user_id=admin_user.id,
    )
    inst_id = inst.id
    rows = await _rows(db_session, assigned_to_instance_id=inst_id)
    assert len(rows) == 1
    assert rows[0].event_id == pools.b and rows[0].id in pools.of("B", AUTO)
    assert rows[0].is_available is False


async def test_openstack_path_uses_event_pool(db_session, pools, admin_user, monkeypatch):
    async def fake(self, **kw):
        return {"id": "os-1", "status": "BUILD"}

    monkeypatch.setattr(OpenStackService, "create_instance_on_openstack", fake)
    inst = await OpenStackService(db_session).create_and_track_instance(
        name="os-b", flavor_id="f", image_id="i", network_id="n", event_id=pools.b,
        created_by_user_id=admin_user.id,
    )
    inst_id = inst.id
    rows = await _rows(db_session, assigned_to_instance_id=inst_id)
    assert [r.event_id for r in rows] == [pools.b]
    assert rows[0].id in pools.of("B", AUTO)


async def _instance(db, event_id, **kw):
    inst = Instance(name=f"i-{uuid.uuid4().hex[:6]}", provider="digitalocean", image_id="x",
                    status="ACTIVE", provider_instance_id=uuid.uuid4().hex[:10],
                    event_id=event_id, **kw)
    db.add(inst)
    await db.commit()
    return inst


async def test_cycle_vpn_stays_in_instance_event(db_session, pools):
    inst_id = (await _instance(db_session, pools.b)).id
    first = (await _rows(db_session, pools.of("B", AUTO)))[0]
    first.assigned_to_instance_id = inst_id
    first.is_available = False
    await db_session.commit()
    first_id = first.id

    inst = await db_session.get(Instance, inst_id)
    result = await AgentService(db_session).cycle_vpn(inst, None)
    assert result["endpoint"] == "vpn.example.org:51820"
    rows = await _rows(db_session, assigned_to_instance_id=inst_id)
    assert {r.id for r in rows} == set(pools.of("B", AUTO))
    burned = next(r for r in rows if r.id == first_id)
    assert burned.event_id == pools.b and burned.is_available is False


async def test_cycle_vpn_without_event_fails(db_session, pools):
    inst = await _instance(db_session, None)
    with pytest.raises(ValueError, match="no event"):
        await AgentService(db_session).cycle_vpn(inst, None)
    # Nothing was assigned from any pool.
    assert all(r.is_available for r in await _rows(db_session, pools.of("NULL", AUTO)))


async def test_failed_create_releases_reserved_vpn(db_session, pools, admin_user, do_create):
    do_create["mode"] = "raise"
    t = await _do_template(db_session, pools.a, admin_user.id)
    admin_id = admin_user.id
    with pytest.raises(RuntimeError, match="provider exploded"):
        await InstanceService(db_session).create_from_template(
            template_id=t.id, name="boom", assigned_to_user_id=admin_id, created_by_user_id=admin_id,
        )
    assert do_create["calls"] == 1
    rows = await _rows(db_session, assignment_type=AUTO)  # every pool: none left reserved
    assert all(r.is_available for r in rows), "reserved VPN not released"
    assert all(r.assigned_to_instance_id is None and r.assigned_instance_at is None for r in rows)
    assert sorted(r.id for r in rows if r.event_id == pools.a) == pools.of("A", AUTO)
    db_session.expire_all()
    assert (await db_session.execute(select(func.count(Instance.id)))).scalar() == 0


async def test_participant_route_failed_create_releases_vpn(client, db_session, pools, admin_user,
                                                            invitee_user, do_create):
    do_create["mode"] = "raise"
    t = await _do_template(db_session, pools.a, admin_user.id)
    template_id = t.id
    await _login(client, invitee_user, "invitee123")
    r = await client.post("/api/participants/instances", json={"template_id": template_id, "name": "x"})
    assert r.status_code == 500, r.text
    assert r.json()["detail"] == "Failed to provision instance"
    assert do_create["calls"] == 1
    rows = await _rows(db_session, assignment_type=AUTO)  # every pool: none left reserved
    assert all(r.is_available and r.assigned_to_instance_id is None for r in rows)


async def test_provider_returns_none_saves_error_row_and_releases_vpn(db_session, pools, admin_user,
                                                                      do_create):
    do_create["mode"] = "none"
    t = await _do_template(db_session, pools.a, admin_user.id)
    inst = await InstanceService(db_session).create_from_template(
        template_id=t.id, name="nope", assigned_to_user_id=admin_user.id,
        created_by_user_id=admin_user.id,
    )
    inst_id = inst.id
    db_session.expire_all()
    saved = await db_session.get(Instance, inst_id)
    assert saved.status == "ERROR"
    assert saved.vpn_ip is None and saved.vpn_config_token is None
    rows = await _rows(db_session, assignment_type=AUTO)  # every pool: none left reserved
    assert all(r.is_available and r.assigned_to_instance_id is None for r in rows)


async def test_success_links_vpn_in_the_instance_commit(db_session, pools, admin_user, do_create,
                                                         monkeypatch):
    t = await _do_template(db_session, pools.a, admin_user.id)
    admin_id = admin_user.id

    commits_after_provider = []
    real_commit = db_session.commit

    async def counting_commit():
        if do_create["calls"]:
            commits_after_provider.append(1)
        await real_commit()

    monkeypatch.setattr(db_session, "commit", counting_commit)
    inst = await InstanceService(db_session).create_and_track_instance(
        name="ok", provider="digitalocean", event_id=pools.a, template_id=None,
        assigned_to_user_id=admin_id, created_by_user_id=admin_id,
    )
    assert len(commits_after_provider) == 1  # instance insert + VPN link together
    inst_id = inst.id
    db_session.expire_all()
    saved = await db_session.get(Instance, inst_id)
    token, vpn_ip = saved.vpn_config_token, saved.vpn_ip
    assert token is not None
    rows = await _rows(db_session, assigned_to_instance_id=inst_id)
    assert len(rows) == 1 and rows[0].event_id == pools.a
    assert rows[0].ipv4_address == vpn_ip


async def test_openstack_failed_create_releases_vpn(db_session, pools, admin_user, monkeypatch):
    async def boom(self, **kw):
        raise RuntimeError("openstack exploded")

    monkeypatch.setattr(OpenStackService, "create_instance_on_openstack", boom)
    with pytest.raises(RuntimeError):
        await OpenStackService(db_session).create_and_track_instance(
            name="os-x", flavor_id="f", image_id="i", network_id="n", event_id=pools.a,
        )
    rows = await _rows(db_session, assignment_type=AUTO)  # every pool: none left reserved
    assert all(r.is_available and r.assigned_to_instance_id is None for r in rows)


async def test_openstack_no_server_releases_vpn(db_session, pools, monkeypatch):
    async def none(self, **kw):
        return None

    monkeypatch.setattr(OpenStackService, "create_instance_on_openstack", none)
    inst = await OpenStackService(db_session).create_and_track_instance(
        name="os-none", flavor_id="f", image_id="i", network_id="n", event_id=pools.a,
    )
    inst_id = inst.id
    db_session.expire_all()
    saved = await db_session.get(Instance, inst_id)
    assert saved.status == "ERROR" and saved.vpn_config_token is None
    rows = await _rows(db_session, assignment_type=AUTO)  # every pool: none left reserved
    assert all(r.is_available and r.assigned_to_instance_id is None for r in rows)


async def test_release_never_touches_linked_rows(db_session, pools, invitee_user):
    svc = VPNService(db_session)
    inst = await _instance(db_session, pools.a)
    ok, _, vpn = await svc.assign_vpn_to_instance(inst.id, event_id=pools.a)
    vpn_id = vpn.id
    await svc.release_instance_reservation(vpn_id)
    (row,) = await _rows(db_session, [vpn_id])
    assert row.is_available is False and row.assigned_to_instance_id is not None


# --------------------------------------------------------------------------- 5. import

CONF = """[Interface]
PrivateKey = {key}
Address = 10.250.1.{n}/32

[Peer]
PublicKey = HIgo9xNzJMWLKASShiTqIybxZ0U3wGLiUeJ1PKf8ykw=
Endpoint = vpn.example.org:51820
AllowedIPs = 10.0.0.0/8
"""


def _zip(n_from, n_to):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for n in range(n_from, n_to):
            zf.writestr(f"c{n}.conf", CONF.format(key=f"k{n:02d}" + "A" * 40, n=n))
    return buf.getvalue()


async def _run_job(db, job_id):
    svc = VPNImportService(db)
    job = await db.get(VPNImportJob, job_id)
    await svc.process_job(job)
    return job


async def test_import_stamps_job_event_and_dedups_globally(db_session, pools, mock_r2):
    svc = VPNImportService(db_session)
    job_a = await svc.stage_upload(_zip(0, 2), "a.zip", USER, None, None, event_id=pools.a)
    await db_session.commit()
    await _run_job(db_session, job_a.id)

    job_b = await svc.stage_upload(_zip(0, 4), "b.zip", AUTO, None, None, event_id=pools.b)
    await db_session.commit()
    job = await _run_job(db_session, job_b.id)
    assert job.status == VPNImportJobStatus.COMPLETED.value
    assert (job.imported_count, job.skipped_count) == (2, 2)  # c0, c1 already in A

    rows = await _rows(db_session)
    imported = [r for r in rows if r.ipv4_address.startswith("10.250.1.")]
    by_event = {}
    for r in imported:
        by_event.setdefault(r.event_id, []).append(r.ipv4_address)
    assert sorted(by_event[pools.a]) == ["10.250.1.0", "10.250.1.1"]
    assert sorted(by_event[pools.b]) == ["10.250.1.2", "10.250.1.3"]


async def test_import_job_without_event_fails_without_rows(db_session, pools, mock_r2):
    svc = VPNImportService(db_session)
    job = await svc.stage_upload(_zip(10, 12), "x.zip", USER, None, None, event_id=pools.a)
    job.event_id = None  # a job queued before pools were per event
    await db_session.commit()
    job = await _run_job(db_session, job.id)
    assert job.status == VPNImportJobStatus.FAILED.value
    assert "no target event" in job.last_error
    db_session.expire_all()
    assert (await db_session.execute(
        select(func.count(VPNCredential.id)).where(VPNCredential.ipv4_address.like("10.250.1.%"))
    )).scalar() == 0


async def _upload(client, event_id=None):
    url = "/api/vpn/import?assignment_type=USER_REQUESTABLE"
    if event_id is not None:
        url += f"&event_id={event_id}"
    return await client.post(url, files={"file": ("p.zip", _zip(20, 21), "application/zip")})


async def test_import_route_event_choice(client, db_session, pools, admin_user, mock_r2):
    await _login(client, admin_user, "admin123")

    r = await _upload(client)  # omitted: the active event
    assert r.status_code == 200, r.text
    job_id = r.json()["job_id"]
    db_session.expire_all()
    assert (await db_session.get(VPNImportJob, job_id)).event_id == pools.a

    r = await _upload(client, pools.b)  # inactive event: allowed
    assert r.status_code == 200, r.text
    r = await client.get(f"/api/vpn/import-jobs/{r.json()['job_id']}")
    assert r.json()["event_id"] == pools.b

    archived = await _make_event(db_session, "Old CyberX 2025", 2025, archived=True)
    r = await _upload(client, archived.id)
    assert r.status_code == 400, r.text

    r = await _upload(client, 999999)
    assert r.status_code == 404, r.text

    a = await db_session.get(Event, pools.a)
    a.is_active = False
    await db_session.commit()
    r = await _upload(client)
    assert r.status_code == 400, r.text
    assert "Choose the event" in r.json()["detail"]

    db_session.expire_all()
    assert (await db_session.execute(select(func.count(VPNImportJob.id)))).scalar() == 2


async def test_sync_import_path_stamps_event(db_session, pools, mock_r2):
    imported, _, errors = await VPNService(db_session).import_from_zip(
        _zip(30, 32), assignment_type=USER, event_id=pools.b)
    assert (imported, errors) == (2, [])
    rows = await _rows(db_session)
    assert {r.event_id for r in rows if r.ipv4_address.startswith("10.250.1.3")} == {pools.b}


# --------------------------------------------------------------------------- 6. attribute

async def _attribute(client, **body):
    return await client.post("/api/vpn/attribute-unscoped", json=body)


async def test_attribute_by_ids(client, db_session, pools, admin_user):
    admin_id = admin_user.id
    await _login(client, admin_user, "admin123")
    ids = pools.of("NULL", USER)[:2]
    r = await _attribute(client, event_id=pools.b, vpn_ids=ids)
    assert r.status_code == 200, r.text
    assert r.json()["attributed_count"] == 2
    assert {r.event_id for r in await _rows(db_session, ids)} == {pools.b}
    audit = (await db_session.execute(select(AuditLog).where(
        AuditLog.action == "VPN_ATTRIBUTE_UNSCOPED"))).scalar_one()
    assert audit.user_id == admin_id
    assert audit.details["event_id"] == pools.b and audit.details["count"] == 2
    assert sorted(audit.details["vpn_ids"]) == sorted(ids)

    # Now attributed rows are part of B's pool.
    ok, _, vpn = await VPNService(db_session).assign_vpn_to_instance(0, event_id=pools.b)
    assert ok


async def test_attribute_by_ids_refuses_scoped_rows(client, db_session, pools, admin_user):
    await _login(client, admin_user, "admin123")
    ids = [pools.of("NULL", USER)[0], pools.of("A", USER)[0]]
    r = await _attribute(client, event_id=pools.b, vpn_ids=ids)
    assert r.status_code == 409, r.text
    rows = await _rows(db_session, ids)
    assert {r.id: r.event_id for r in rows} == {ids[0]: None, ids[1]: pools.a}


async def test_attribute_all_by_expected_count(client, db_session, pools, admin_user):
    await _login(client, admin_user, "admin123")
    null_ids = [i for k, v in pools.ids.items() if k[0] == "NULL" for i in v]

    r = await _attribute(client, event_id=pools.a, expected_count=len(null_ids) - 1)
    assert r.status_code == 409, r.text
    assert all(r.event_id is None for r in await _rows(db_session, null_ids))

    r = await _attribute(client, event_id=pools.a)  # neither ids nor count
    assert r.status_code == 400, r.text

    r = await _attribute(client, event_id=pools.a, expected_count=len(null_ids))
    assert r.status_code == 200, r.text
    assert r.json()["attributed_count"] == len(null_ids)
    assert {r.event_id for r in await _rows(db_session, null_ids)} == {pools.a}
    assert await VPNService(db_session).get_unscoped_count() == 0


async def test_attribute_refuses_archived_or_missing_event(client, db_session, pools, admin_user):
    archived = await _make_event(db_session, "Old CyberX 2025", 2025, archived=True)
    await _login(client, admin_user, "admin123")
    n = await VPNService(db_session).get_unscoped_count()
    r = await _attribute(client, event_id=archived.id, expected_count=n)
    assert r.status_code == 409, r.text
    assert "delete" in r.json()["detail"]
    r = await _attribute(client, event_id=999999, expected_count=n)
    assert r.status_code == 404, r.text
    assert await VPNService(db_session).get_unscoped_count() == n


async def test_attribute_requires_manage_pool(client, db_session, pools, sponsor_user):
    await _login(client, sponsor_user, "sponsor123")
    r = await _attribute(client, event_id=pools.a, expected_count=6)
    assert r.status_code == 403, r.text
    assert await VPNService(db_session).get_unscoped_count() == 6


async def test_attribute_service_raises_typed_errors(db_session, pools):
    with pytest.raises(VPNEventError) as e:
        await VPNService(db_session).attribute_unscoped(pools.a, vpn_ids=[999999])
    assert e.value.status_code == 409


# --------------------------------------------------------------------------- 7. stats + list

async def test_stats_and_list_filters(client, db_session, pools, admin_user):
    await _login(client, admin_user, "admin123")

    r = await client.get("/api/vpn/stats")
    assert r.json() == {"total_credentials": 18, "available_count": 18,
                        "assigned_count": 0, "unscoped_count": 6}
    r = await client.get(f"/api/vpn/stats?event_id={pools.a}")
    assert r.json() == {"total_credentials": 6, "available_count": 6,
                        "assigned_count": 0, "unscoped_count": 6}

    r = await client.get(f"/api/vpn/stats/instance-pool?event_id={pools.b}")
    assert r.json() == {"total": 2, "available": 2, "assigned": 0, "unscoped_count": 6}

    r = await client.get(f"/api/vpn/credentials?event_id={pools.b}&page_size=100")
    items = r.json()["items"]
    assert len(items) == 6 and {i["event_id"] for i in items} == {pools.b}

    r = await client.get(f"/api/vpn/credentials?unscoped=true&event_id={pools.a}&page_size=100")
    items = r.json()["items"]
    assert len(items) == 6 and {i["event_id"] for i in items} == {None}

    r = await client.get("/api/vpn/credentials?group_by=event_id")
    assert r.json()["total"] == 18


async def test_dashboard_vpn_stats_are_active_event(client, db_session, pools, admin_user):
    await _login(client, admin_user, "admin123")
    r = await client.get("/api/admin/dashboard")
    assert r.status_code == 200, r.text
    vpn = r.json()["stats"]["vpn"]
    assert (vpn["total_credentials"], vpn["unscoped_count"]) == (6, 6)


# --------------------------------------------------------------------------- event delete

async def test_event_delete_refused_while_it_has_vpns(client, db_session, pools, admin_user):
    await _login(client, admin_user, "admin123")
    r = await client.delete(f"/api/events/{pools.b}")
    assert r.status_code == 409, r.text
    db_session.expire_all()
    assert await db_session.get(Event, pools.b) is not None


# --------------------------------------------------------------------------- 12. Postgres concurrency

async def test_concurrent_requests_get_disjoint_rows_from_event(async_engine, db_session, pools,
                                                                invitee_user, sponsor_user):
    if async_engine.dialect.name != "postgresql":
        pytest.skip("SKIP LOCKED is Postgres-only; run with TEST_DATABASE_URL=postgresql+asyncpg://…")
    db_session.add_all([_vpn(pools.a, USER) for _ in range(12)])  # A: 15 user rows
    await db_session.commit()
    users = [invitee_user.id, sponsor_user.id]
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)

    async def take(user_id):
        async with factory() as s:
            _, _, vpns = await VPNService(s).request_vpns(user_id, 10, event_id=pools.a)
            return [(v.id, v.event_id) for v in vpns]

    got_a, got_b = await asyncio.gather(take(users[0]), take(users[1]))
    ids_a, ids_b = {i for i, _ in got_a}, {i for i, _ in got_b}
    assert not ids_a & ids_b
    assert len(ids_a) + len(ids_b) == 15
    assert {e for _, e in got_a + got_b} == {pools.a}
