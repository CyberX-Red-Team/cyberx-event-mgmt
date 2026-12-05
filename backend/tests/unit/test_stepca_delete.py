"""Removing a CA chain's step-ca sidecar: an unconfirmed removal must not be
treated as done. The CA material lives in the sidecar (a Cloudflare container's
storage), so deleting the chain's row and R2 files anyway would orphan a
running CA with no record pointing at it."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from app.models.tls_certificate import CAChain
from app.services.stepca_service import StepCADeletionError, StepCAService
from tests.personal_data_seed import make_event

pytestmark = pytest.mark.asyncio


class _Sidecars:
    provider = "cloudflare"

    def __init__(self, ok: bool):
        self.ok = ok
        self.deleted = []

    async def delete_service(self, service_id: str) -> bool:
        self.deleted.append(service_id)
        return self.ok


async def _chain(db, **kw):
    event = await make_event(db, "CA Event")
    chain = CAChain(name="CA", event_id=event.id, render_service_id="cyberx-stepca-ca",
                    step_ca_url="http://cyberx-stepca-ca.cyberx.internal", step_ca_status="running",
                    signing_cert_r2_key="tls/ca-chains/1/signing_ca.crt", **kw)
    db.add(chain)
    await db.commit()
    await db.refresh(chain)
    return chain


def _service(ok: bool) -> StepCAService:
    svc = StepCAService()
    svc.sidecars = _Sidecars(ok)
    return svc


async def test_confirmed_removal_clears_the_sidecar(db_session):
    chain = await _chain(db_session)
    svc = _service(ok=True)
    assert await svc.delete_instance(chain, db_session) is True
    assert svc.sidecars.deleted == ["cyberx-stepca-ca"]
    assert (chain.render_service_id, chain.step_ca_url, chain.step_ca_status) == (None, None, "stopped")


async def test_unconfirmed_removal_raises_and_keeps_the_record(db_session):
    chain = await _chain(db_session)
    svc = _service(ok=False)
    with pytest.raises(StepCADeletionError, match="cyberx-stepca-ca"):
        await svc.delete_instance(chain, db_session)
    await db_session.refresh(chain)
    assert chain.render_service_id == "cyberx-stepca-ca"
    assert chain.step_ca_url == "http://cyberx-stepca-ca.cyberx.internal"


async def test_chain_without_sidecar_needs_no_removal(db_session):
    chain = await _chain(db_session)
    chain.render_service_id = None
    svc = _service(ok=False)  # would fail if called
    assert await svc.delete_instance(chain, db_session) is True
    assert svc.sidecars.deleted == []


async def test_delete_route_returns_502_and_deletes_nothing(authenticated_admin_client, db_session):
    chain = await _chain(db_session)
    with patch("app.api.routes.admin_tls.StepCAService") as Stub:
        Stub.return_value.delete_instance = AsyncMock(side_effect=StepCADeletionError("not removed"))
        Stub.return_value.delete_from_r2 = MagicMock(return_value=True)
        resp = await authenticated_admin_client.delete(f"/api/admin/tls/ca-chains/{chain.id}")
    assert resp.status_code == 502
    Stub.return_value.delete_from_r2.assert_not_called()
    assert (await db_session.execute(select(CAChain).where(CAChain.id == chain.id))).scalar_one_or_none() is not None
