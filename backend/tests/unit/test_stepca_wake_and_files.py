"""Found in the staging archive rehearsal (2026-12-05):

1. A Cloudflare CA's container sleeps after 30 idle minutes; a status check then
   records "stopped" and issuance refused with "CA chain is not running" until
   an admin clicked Start. Issuance now wakes an idle Cloudflare CA instead.
2. Issuance writes <cn>.crt, <cn>.key and <cn>.ca-chain.crt; deletion only
   removed the two stored keys, leaving every certificate's chain file in R2.
"""
from types import SimpleNamespace

import pytest

from app.services.stepca_service import StepCAService, cert_file_name, certificate_r2_keys

pytestmark = pytest.mark.asyncio


# ------------------------------------------------------------------ R2 files

def _cert(cn, bundle=True, key=True):
    prefix = "tls/certificates/3/2"
    stem = cert_file_name(cn)
    return SimpleNamespace(common_name=cn,
                           cert_bundle_r2_key=f"{prefix}/{stem}.crt" if bundle else None,
                           private_key_r2_key=f"{prefix}/{stem}.key" if key else None)


def test_certificate_owns_bundle_key_and_chain_file():
    assert certificate_r2_keys(_cert("host.example.org")) == [
        "tls/certificates/3/2/host.example.org.crt",
        "tls/certificates/3/2/host.example.org.key",
        "tls/certificates/3/2/host.example.org.ca-chain.crt",
    ]


def test_wildcard_names_map_like_issuance_does():
    keys = certificate_r2_keys(_cert("*.example.org"))
    assert keys[-1] == "tls/certificates/3/2/wildcard.example.org.ca-chain.crt"


def test_no_bundle_means_no_derived_chain_file():
    assert certificate_r2_keys(_cert("h.example.org", bundle=False)) == ["tls/certificates/3/2/h.example.org.key"]


# ------------------------------------------------------------------- wake-up

class _Sidecars:
    def __init__(self, provider, start_ok=True):
        self.provider = provider
        self.start_ok = start_ok
        self.started = []

    async def start_service(self, service_id, health_url):
        self.started.append(service_id)
        return self.start_ok


class _DB:
    async def commit(self):
        pass


def _service(provider, start_ok=True):
    svc = StepCAService()
    svc.sidecars = _Sidecars(provider, start_ok)
    return svc


def _chain(status, service_id="cyberx-stepca-ca"):
    return SimpleNamespace(id=7, step_ca_status=status, render_service_id=service_id,
                           step_ca_url="http://cyberx-stepca-ca.cyberx.internal")


async def test_running_ca_needs_nothing():
    svc = _service("cloudflare")
    assert await svc.ensure_running(_chain("running"), _DB()) is True
    assert svc.sidecars.started == []


async def test_idle_cloudflare_ca_is_woken_then_running():
    svc = _service("cloudflare")
    chain = _chain("stopped")
    assert await svc.ensure_running(chain, _DB()) is True
    assert svc.sidecars.started == ["cyberx-stepca-ca"]
    assert chain.step_ca_status == "running"


async def test_wake_failure_is_refused():
    svc = _service("cloudflare", start_ok=False)
    chain = _chain("stopped")
    assert await svc.ensure_running(chain, _DB()) is False
    assert chain.step_ca_status == "error"


@pytest.mark.parametrize("provider,status,service_id", [
    ("render", "stopped", "srv-1"),          # Render: stopped = an admin suspended it
    ("cloudflare", "error", "cyberx-stepca-ca"),
    ("cloudflare", "stopped", None),          # never initialized
])
async def test_other_states_are_refused(provider, status, service_id):
    svc = _service(provider)
    assert await svc.ensure_running(_chain(status, service_id), _DB()) is False
    assert svc.sidecars.started == []
