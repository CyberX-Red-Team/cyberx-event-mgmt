"""Admin instance create (single and bulk) respects the provider caps (#129).

Only the provider-facing create methods are mocked
(InstanceService.create_and_track_instance, OpenStackService.bulk_create_instances),
never whole classes.
"""
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.models.app_setting import AppSetting
from app.models.audit_log import AuditLog
from app.models.instance import Instance
from app.services.instance_service import InstanceService
from app.services.openstack_service import OpenStackService

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _set_cap(db, provider, value):
    db.add(AppSetting(key=f"provider_max_instances_{provider}", value=str(value)))
    await db.commit()


async def _existing(db, provider, n, *, deleted=0):
    from datetime import datetime, timezone
    for i in range(n + deleted):
        db.add(Instance(
            name=f"{provider}-{i}", image_id="img", provider=provider, status="ACTIVE",
            provider_instance_id=f"{provider}-pid-{i}",
            deleted_at=datetime.now(timezone.utc) if i >= n else None,
        ))
    await db.commit()


BULK = {"name_prefix": "cs", "count": 3, "image_id": "img", "flavor_id": "m1"}
SINGLE = {"name": "one", "provider": "digitalocean", "image_id": "ubuntu", "size_slug": "s-1vcpu-1gb",
          "region": "nyc3"}


class TestBulk:

    async def test_over_headroom_is_refused_whole(self, authenticated_admin_client, db_session):
        await _set_cap(db_session, "openstack", 4)
        await _existing(db_session, "openstack", 2, deleted=3)  # deleted rows don't count
        with patch.object(OpenStackService, "bulk_create_instances", new=AsyncMock()) as create:
            r = await authenticated_admin_client.post("/api/instances/bulk", json=BULK)

        assert r.status_code == 409, r.text
        assert "cap of 4 (currently 2)" in r.json()["detail"]
        create.assert_not_awaited()

    async def test_within_headroom_creates(self, authenticated_admin_client, db_session):
        await _set_cap(db_session, "openstack", 5)
        await _existing(db_session, "openstack", 2)
        with patch.object(OpenStackService, "bulk_create_instances",
                          new=AsyncMock(return_value=(3, []))) as create:
            r = await authenticated_admin_client.post("/api/instances/bulk", json=BULK)

        assert r.status_code == 201, r.text
        assert r.json()["success_count"] == 3
        assert create.await_args.kwargs["count"] == 3
        audit = (await db_session.execute(
            select(AuditLog).where(AuditLog.action == "BULK_INSTANCE_CREATE")
        )).scalars().one()
        assert audit.details["provider_cap"] == 5 and audit.details["provider_count_before"] == 2

    async def test_cap_zero_is_unlimited(self, authenticated_admin_client, db_session):
        await _set_cap(db_session, "openstack", 0)
        await _existing(db_session, "openstack", 10)
        with patch.object(OpenStackService, "bulk_create_instances",
                          new=AsyncMock(return_value=(3, []))) as create:
            r = await authenticated_admin_client.post("/api/instances/bulk", json=BULK)

        assert r.status_code == 201, r.text
        create.assert_awaited_once()

    async def test_other_providers_dont_count(self, authenticated_admin_client, db_session):
        await _set_cap(db_session, "openstack", 3)
        await _existing(db_session, "digitalocean", 10)
        with patch.object(OpenStackService, "bulk_create_instances",
                          new=AsyncMock(return_value=(3, []))):
            r = await authenticated_admin_client.post("/api/instances/bulk", json=BULK)

        assert r.status_code == 201, r.text


class TestSingle:

    async def test_at_cap_is_refused(self, authenticated_admin_client, db_session):
        await _set_cap(db_session, "digitalocean", 2)
        await _existing(db_session, "digitalocean", 2)
        with patch.object(InstanceService, "create_and_track_instance", new=AsyncMock()) as create:
            r = await authenticated_admin_client.post("/api/instances", json=SINGLE)

        assert r.status_code == 409, r.text
        assert "cap of 2 (currently 2)" in r.json()["detail"]
        create.assert_not_awaited()

    async def test_below_cap_creates(self, authenticated_admin_client, db_session, admin_user):
        # The row the mocked create returns is already saved, so it counts too: 1 + 1 < 3.
        await _set_cap(db_session, "digitalocean", 3)
        await _existing(db_session, "digitalocean", 1)
        made = Instance(name="one", image_id="ubuntu", provider="digitalocean", status="BUILD",
                        provider_instance_id="d-new", created_by_user_id=admin_user.id)
        db_session.add(made)
        await db_session.commit()
        await db_session.refresh(made)
        with patch.object(InstanceService, "create_and_track_instance",
                          new=AsyncMock(return_value=made)) as create:
            r = await authenticated_admin_client.post("/api/instances", json=SINGLE)

        assert r.status_code == 201, r.text
        create.assert_awaited_once()
        assert create.await_args.kwargs["provider"] == "digitalocean"
