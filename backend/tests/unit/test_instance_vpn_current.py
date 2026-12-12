"""get_instance_vpn returns the VPN an instance is using now (#131).

An agent VPN cycle burns the old credential but keeps its instance link, so an
instance can have several linked rows. The current one is the most recently
linked (assigned_instance_at), never the participant timestamp assigned_at.
Postgres sorts NULLs first in DESC, so the NULL cases matter there.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.event import Event, generate_slug
from app.models.instance import Instance
from app.models.vpn import VPNCredential
from app.services.agent_service import AgentService
from app.services.vpn_service import VPNService

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

AUTO = "INSTANCE_AUTO_ASSIGN"
NOW = datetime.now(timezone.utc)


def _vpn(event_id, n, **kw):
    return VPNCredential(
        interface_ip=f"10.251.0.{n}/32", ipv4_address=f"10.251.0.{n}",
        private_key=f"key-{uuid.uuid4().hex}", endpoint="vpn.example.org:51820",
        key_type="vpn", assignment_type=AUTO, is_available=True, event_id=event_id, **kw,
    )


@pytest.fixture
async def setup(db_session):
    """An event with a pool of 5 instance VPNs, and an instance on it."""
    event = Event(
        name="Cycle Test 2027", slug=generate_slug("Cycle Test 2027"), year=2027,
        start_date=NOW + timedelta(days=30), end_date=NOW + timedelta(days=37),
        is_active=False, vpn_available=True, is_archived=False, test_mode=False,
        terms_version="1.0",
    )
    db_session.add(event)
    await db_session.commit()
    event_id = event.id
    rows = [_vpn(event_id, n) for n in range(2, 7)]
    db_session.add_all(rows)
    inst = Instance(name="cycler", provider="digitalocean", image_id="x", status="ACTIVE",
                    provider_instance_id="d-1", event_id=event_id)
    db_session.add(inst)
    await db_session.commit()
    return {"event_id": event_id, "instance_id": inst.id, "vpn_ids": [r.id for r in rows]}


async def _link(db, vpn_id, instance_id, *, at, assigned_at=None):
    row = await db.get(VPNCredential, vpn_id)
    row.assigned_to_instance_id = instance_id
    row.assigned_instance_at = at
    row.assigned_at = assigned_at
    row.is_available = False
    await db.commit()


async def _current_id(db, instance_id):
    db.expire_all()
    vpn = await VPNService(db).get_instance_vpn(instance_id)
    return vpn.id if vpn else None


async def test_single_vpn(db_session, setup):
    s = setup
    await _link(db_session, s["vpn_ids"][0], s["instance_id"], at=NOW)
    assert await _current_id(db_session, s["instance_id"]) == s["vpn_ids"][0]


async def test_no_vpn(db_session, setup):
    assert await _current_id(db_session, setup["instance_id"]) is None


async def test_newest_link_wins_over_participant_timestamp(db_session, setup):
    s = setup
    old, new = s["vpn_ids"][:2]
    # The older link carries a recent participant timestamp; it must not win.
    await _link(db_session, old, s["instance_id"], at=NOW - timedelta(hours=2), assigned_at=NOW)
    await _link(db_session, new, s["instance_id"], at=NOW - timedelta(hours=1))
    assert await _current_id(db_session, s["instance_id"]) == new


async def test_null_link_time_sorts_last(db_session, setup):
    s = setup
    legacy, dated = s["vpn_ids"][:2]
    await _link(db_session, legacy, s["instance_id"], at=None)
    await _link(db_session, dated, s["instance_id"], at=NOW - timedelta(days=1))
    assert await _current_id(db_session, s["instance_id"]) == dated


async def test_cycles_return_the_newest_and_burn_the_previous_live_vpn(db_session, setup):
    s = setup
    instance_id = s["instance_id"]
    first = s["vpn_ids"][0]
    await _link(db_session, first, instance_id, at=NOW - timedelta(minutes=10))

    live = first
    for _ in range(2):
        assert await _current_id(db_session, instance_id) == live
        inst = await db_session.get(Instance, instance_id)
        result = await AgentService(db_session).cycle_vpn(inst, None)

        db_session.expire_all()
        new = (await db_session.execute(
            select(VPNCredential).where(VPNCredential.ipv4_address == result["ipv4_address"])
        )).scalar_one()
        assert new.id != live
        assert await _current_id(db_session, instance_id) == new.id
        inst = await db_session.get(Instance, instance_id)
        assert inst.vpn_ip == new.ipv4_address
        burned = await db_session.get(VPNCredential, live)
        assert burned.assigned_to_instance_id == instance_id and burned.is_available is False
        live = new.id

    linked = (await db_session.execute(
        select(VPNCredential.id).where(VPNCredential.assigned_to_instance_id == instance_id)
    )).scalars().all()
    assert len(linked) == 3
