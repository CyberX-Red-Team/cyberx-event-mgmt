"""CloudflareSidecarManager against a fake of the portal Worker's sidecar control API.

The fake mirrors cloudflare/workers/portal/src/sidecars.ts: POST /stepca/<name>
stores env and returns {id, url}; GET .../status; POST .../stop; DELETE.
"""
import httpx
import pytest

from app.services.sidecar_manager import CloudflareSidecarManager

CONTROL = "http://sidecars.cyberx.internal"
GOTENBERG = "http://gotenberg.cyberx.internal"


class FakeSidecars:
    def __init__(self, healthy_after=0):
        self.cas: dict[str, dict] = {}
        self.calls: list[str] = []
        self.health_polls = 0
        self.healthy_after = healthy_after

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        self.calls.append(f"{request.method} {url.host}{url.path}")
        if url.path == "/health":
            self.health_polls += 1
            if self.health_polls <= self.healthy_after:
                raise httpx.ConnectError("waking up", request=request)
            return httpx.Response(200, json={"status": "ok"})
        if url.host != "sidecars.cyberx.internal":
            return httpx.Response(404)
        parts = url.path.strip("/").split("/")
        name = parts[1]
        if request.method == "POST" and len(parts) == 2:
            import json
            self.cas[name] = {"env": json.loads(request.content)["env"], "running": False}
            return httpx.Response(200, json={"id": name, "url": f"http://{name}.cyberx.internal"})
        if request.method == "GET" and parts[-1] == "status":
            ca = self.cas.get(name)
            return httpx.Response(200, json={"id": name, "configured": ca is not None, "running": bool(ca and ca["running"])})
        if request.method == "POST" and parts[-1] == "stop":
            return httpx.Response(200, json={"id": name, "stopped": True})
        if request.method == "DELETE":
            self.cas.pop(name, None)
            return httpx.Response(200, json={"id": name, "deleted": True})
        return httpx.Response(405)


@pytest.fixture
def cf(monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "CLOUDFLARE_SIDECAR_URL", CONTROL)
    monkeypatch.setattr(get_settings(), "GOTENBERG_URL", GOTENBERG)
    fake = FakeSidecars(healthy_after=2)

    async def no_sleep(_):
        return None

    mgr = CloudflareSidecarManager(
        client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)),
        sleep=no_sleep,
    )
    return mgr, fake


async def test_gotenberg_start_waits_for_health_and_stop_is_idle(cf):
    mgr, fake = cf
    assert mgr.enabled
    assert await mgr.start_gotenberg() is True
    assert fake.health_polls == 3  # two "waking up" failures, then ready
    assert fake.calls[-1] == "GET gotenberg.cyberx.internal/health"
    assert await mgr.stop_gotenberg() is True  # sleeps on its own


async def test_stepca_lifecycle(cf):
    mgr, fake = cf
    env_vars = [{"key": "STEPCA_ROOT_CERT_B64", "value": "cm9vdA=="}, {"key": "STEPCA_PROVISIONER_NAME", "value": "cyberx"}]
    svc = await mgr.create_service("cyberx-stepca-chiton", "./Dockerfile.stepca", env_vars)
    assert svc == {"id": "cyberx-stepca-chiton", "url": "http://cyberx-stepca-chiton.cyberx.internal"}
    assert fake.cas["cyberx-stepca-chiton"]["env"] == {"STEPCA_ROOT_CERT_B64": "cm9vdA==", "STEPCA_PROVISIONER_NAME": "cyberx"}

    assert await mgr.wait_until_ready(svc["id"], f"{svc['url']}/health") is True
    assert await mgr.get_service_status(svc["id"]) == "stopped"  # idle until used
    fake.cas[svc["id"]]["running"] = True
    assert await mgr.get_service_status(svc["id"]) == "running"
    assert await mgr.stop_service(svc["id"]) is True
    assert await mgr.delete_service(svc["id"]) is True
    assert await mgr.get_service_status(svc["id"]) == "error"  # no longer configured


async def test_health_timeout_reports_not_ready(cf, monkeypatch):
    mgr, fake = cf
    fake.healthy_after = 10_000
    assert await mgr.start_service("cyberx-stepca-x", "http://cyberx-stepca-x.cyberx.internal/health") is False


async def test_control_api_errors_are_reported_not_raised(cf):
    mgr, _ = cf

    def boom(request):
        raise httpx.ConnectError("no route", request=request)

    mgr._client_factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(boom))
    assert await mgr.create_service("cyberx-stepca-x", "./Dockerfile.stepca", []) is None
    assert await mgr.stop_service("cyberx-stepca-x") is False
    assert await mgr.get_service_status("cyberx-stepca-x") == "error"
    assert await mgr.delete_service("cyberx-stepca-x") is False


async def test_stepca_service_uses_portless_url_so_jwt_audience_matches(cf, monkeypatch):
    """StepCAService derives the token audience port from step_ca_url; a portless
    URL gives 10000, which is what the Worker starts step-ca on (PORT=10000)."""
    from urllib.parse import urlparse

    mgr, _ = cf
    svc = await mgr.create_service("cyberx-stepca-aud", "./Dockerfile.stepca", [])
    assert urlparse(svc["url"]).port is None
