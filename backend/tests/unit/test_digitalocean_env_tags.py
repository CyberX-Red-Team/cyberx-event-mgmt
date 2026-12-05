"""Staging and production share one DigitalOcean team: droplets are tagged with
the environment that created them, and a delete only goes through for the
caller's own environment (untagged droplets are production's)."""
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.config import get_settings
from app.services.digitalocean_service import DigitalOceanService, droplet_env, env_tag

pytestmark = pytest.mark.asyncio


@pytest.fixture
def service(monkeypatch):
    svc = DigitalOceanService(session=None)
    monkeypatch.setattr(svc.settings, "DO_API_TOKEN", "test-token")
    return svc


def _env(svc, monkeypatch, name):
    monkeypatch.setattr(svc.settings, "ENVIRONMENT", name)


def _lookup(tags=None, status=200):
    body = {"droplet": {"id": 1, "tags": tags or []}} if status == 200 else {}
    return AsyncMock(return_value=httpx.Response(status, json=body))


async def test_create_tags_droplet_with_environment(service, monkeypatch):
    _env(service, monkeypatch, "staging")
    post = AsyncMock(return_value=httpx.Response(202, json={"droplet": {"id": 7}}))
    with patch.object(httpx.AsyncClient, "post", new=post):
        await service.create_instance(name="t", size="s-1vcpu-1gb", image="ubuntu", region="nyc3")
    assert post.call_args.kwargs["json"]["tags"] == ["cyberx", "env:staging"]


@pytest.mark.parametrize("env,tags,allowed", [
    ("staging", ["cyberx", "env:staging"], True),
    ("staging", ["cyberx", "env:production"], False),
    ("staging", [], False),                       # untagged = production's
    ("production", ["cyberx", "env:production"], True),
    ("production", ["cyberx", "env:staging"], False),
    ("production", [], True),                     # pre-tagging production droplets
])
async def test_delete_only_own_environment(service, monkeypatch, env, tags, allowed):
    _env(service, monkeypatch, env)
    delete = AsyncMock(return_value=httpx.Response(204))
    with patch.object(httpx.AsyncClient, "get", new=_lookup(tags)), \
         patch.object(httpx.AsyncClient, "delete", new=delete):
        ok = await service.delete_instance("1")
    assert ok is allowed
    assert delete.await_count == (1 if allowed else 0)


async def test_delete_refused_when_lookup_fails(service, monkeypatch):
    _env(service, monkeypatch, "staging")
    delete = AsyncMock(return_value=httpx.Response(204))
    with patch.object(httpx.AsyncClient, "get", new=_lookup(status=500)), \
         patch.object(httpx.AsyncClient, "delete", new=delete):
        assert await service.delete_instance("1") is False
    delete.assert_not_awaited()


async def test_already_gone_droplet_counts_as_deleted(service, monkeypatch):
    _env(service, monkeypatch, "staging")
    with patch.object(httpx.AsyncClient, "get", new=_lookup(status=404)), \
         patch.object(httpx.AsyncClient, "delete", new=AsyncMock(return_value=httpx.Response(404))):
        assert await service.delete_instance("1") is True


async def test_stub_still_short_circuits(service, monkeypatch):
    monkeypatch.setenv("STAGING_STUB_EXTERNALS", "true")
    get = AsyncMock()
    with patch.object(httpx.AsyncClient, "get", new=get):
        assert await service.delete_instance("1") is True
    get.assert_not_awaited()


def test_helpers():
    assert env_tag("Production") == "env:production" and env_tag(None) == "env:development"
    assert droplet_env({"tags": ["cyberx", "env:staging"]}) == "staging"
    assert droplet_env({"tags": None}) is None
