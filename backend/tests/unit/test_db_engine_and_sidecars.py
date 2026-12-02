"""Engine options (PlanetScale flags), sidecar selection, edge download links."""
import base64
import hashlib
import hmac
import ssl
import time
from urllib.parse import parse_qs, urlparse

import pytest

from app.config import Settings
from app.db_engine import build_engine_options


def _settings(url="postgresql://u:p@db.example.com:5432/app", **kw):
    return Settings(DATABASE_URL=url, SECRET_KEY="x", **kw)


def test_defaults_match_previous_engine():
    url, kw = build_engine_options(_settings())
    assert url.startswith("postgresql+asyncpg://u:p@db.example.com:5432/app")
    assert kw["pool_size"] == 20 and kw["max_overflow"] == 50
    assert kw["pool_pre_ping"] is True
    assert kw["connect_args"] == {
        "server_settings": {"jit": "off"},
        "prepared_statement_cache_size": 0,
    }


def test_sslmode_in_url_is_translated_not_passed_to_asyncpg():
    url, kw = build_engine_options(_settings("postgresql://u:p@h/db?sslmode=require&application_name=x"))
    assert "sslmode" not in url
    assert "application_name=x" in url
    assert kw["connect_args"]["ssl"] == "require"


def test_verify_full_builds_verifying_context():
    _, kw = build_engine_options(_settings(DB_SSL_MODE="verify-full"))
    ctx = kw["connect_args"]["ssl"]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.check_hostname is True
    assert ctx.verify_mode == ssl.CERT_REQUIRED


def test_planetscale_connection_string():
    """PlanetScale's documented URL: none of the libpq-only options reach asyncpg."""
    url, kw = build_engine_options(_settings(
        "postgresql://app.branchid:pw@aws-us-east-1.pg.psdb.cloud:5432/postgres"
        "?sslmode=verify-full&sslrootcert=system&sslnegotiation=direct"
    ))
    assert "ssl" not in url.split("@")[1]
    ca = kw["connect_args"]
    assert isinstance(ca["ssl"], ssl.SSLContext) and ca["ssl"].check_hostname
    assert ca["direct_tls"] is True
    assert {"sslmode", "sslrootcert", "sslnegotiation"}.isdisjoint(ca)


class _RecordingContext(ssl.SSLContext):
    """SSLContext that remembers the ALPN protocols set on it (no getter exists)."""
    alpn = None

    def set_alpn_protocols(self, protocols):
        self.alpn = list(protocols)
        super().set_alpn_protocols(protocols)


def _recording_default_context(monkeypatch):
    def factory(*args, **kwargs):
        ctx = _RecordingContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_default_certs()
        return ctx
    monkeypatch.setattr("app.db_engine.ssl_lib.create_default_context", factory)


@pytest.mark.parametrize("sslmode", ["verify-full", "require"])
def test_direct_tls_sets_postgresql_alpn(monkeypatch, sslmode):
    """Postgres 17+ closes a direct TLS connection without ALPN "postgresql" (staging, 2026-12-02)."""
    _recording_default_context(monkeypatch)
    _, kw = build_engine_options(_settings(
        f"postgresql://u:p@h:5432/db?sslmode={sslmode}&sslrootcert=system&sslnegotiation=direct"
    ))
    ca = kw["connect_args"]
    assert ca["direct_tls"] is True
    assert isinstance(ca["ssl"], ssl.SSLContext) and ca["ssl"].alpn == ["postgresql"]
    assert ca["ssl"].check_hostname is (sslmode == "verify-full")


def test_no_alpn_without_direct_tls(monkeypatch):
    _recording_default_context(monkeypatch)
    _, kw = build_engine_options(_settings("postgresql://u:p@h:5432/db?sslmode=verify-full"))
    assert "direct_tls" not in kw["connect_args"] and kw["connect_args"]["ssl"].alpn is None


def test_setting_overrides_url_sslmode():
    _, kw = build_engine_options(_settings("postgresql://u:p@h/db?sslmode=require", DB_SSL_MODE="verify-full"))
    assert isinstance(kw["connect_args"]["ssl"], ssl.SSLContext)


def test_bad_ssl_mode_raises():
    with pytest.raises(ValueError):
        build_engine_options(_settings(DB_SSL_MODE="sometimes"))


def test_pgbouncer_mode_and_small_pool():
    _, kw = build_engine_options(_settings(
        DB_PGBOUNCER_MODE=True, DB_POOL_SIZE=5, DB_MAX_OVERFLOW=2,
        DB_POOL_RECYCLE_SECONDS=1800, DB_APPLICATION_NAME="cyberx-portal",
    ))
    ca = kw["connect_args"]
    assert ca["statement_cache_size"] == 0
    names = {ca["prepared_statement_name_func"]() for _ in range(3)}
    assert len(names) == 3
    assert ca["server_settings"]["application_name"] == "cyberx-portal"
    assert (kw["pool_size"], kw["max_overflow"], kw["pool_recycle"]) == (5, 2, 1800)


def test_migrations_get_no_pool_args():
    _, kw = build_engine_options(_settings(), for_migrations=True)
    assert "pool_size" not in kw


def test_sqlite_url_untouched():
    url, kw = build_engine_options(_settings("sqlite+aiosqlite:///:memory:"))
    assert url == "sqlite+aiosqlite:///:memory:"
    assert kw["connect_args"] == {}
    assert "pool_size" not in kw


# ------------------------------------------------------------------ sidecars

def test_sidecar_factory(monkeypatch):
    from app.config import get_settings
    from app.services.sidecar_manager import (
        CloudflareSidecarManager, RenderSidecarManager, get_sidecar_manager,
    )

    assert isinstance(get_sidecar_manager(), RenderSidecarManager)
    monkeypatch.setattr(get_settings(), "SIDECAR_PROVIDER", "cloudflare")
    assert isinstance(get_sidecar_manager(), CloudflareSidecarManager)


async def test_render_sidecar_delegates():
    from unittest.mock import AsyncMock, MagicMock

    from app.services.sidecar_manager import RenderSidecarManager

    render = MagicMock()
    render.create_private_service = AsyncMock(return_value={"id": "srv-1"})
    render.get_service_info = AsyncMock(return_value={"service": {"suspended": "suspended"}})
    render.wait_for_deploy_live = AsyncMock(return_value=True)
    render.wait_for_service_health = AsyncMock(return_value=True)
    mgr = RenderSidecarManager(render=render)

    assert await mgr.create_service("cyberx-stepca-x", "./Dockerfile.stepca", []) == {
        "id": "srv-1", "url": "https://cyberx-stepca-x:10000"}
    assert await mgr.get_service_status("srv-1") == "stopped"
    assert await mgr.wait_until_ready("srv-1", "https://h/health") is True
    render.create_private_service.assert_awaited_once()


async def test_stepca_uses_sidecar_manager(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from app.services.stepca_service import StepCAService

    svc = StepCAService()
    svc.sidecars = MagicMock()
    svc.sidecars.get_service_status = AsyncMock(return_value="running")
    chain = MagicMock(render_service_id="srv-9")
    assert await svc.get_instance_status(chain) == "running"


# ----------------------------------------------------------- edge downloads

def test_edge_download_link(monkeypatch):
    from app.services.download_service import DownloadService

    svc = DownloadService()
    monkeypatch.setattr(svc.settings, "DOWNLOAD_LINK_MODE", "edge")
    monkeypatch.setattr(svc.settings, "DOWNLOAD_SECRET", "dl-secret")
    monkeypatch.setattr(svc.settings, "DOWNLOAD_BASE_URL", "https://events.example.org/")
    link = svc.generate_link("cpe/2026/cert 1.pdf", expires_in=300)

    parsed = urlparse(link)
    assert parsed.path == "/dl/cpe/2026/cert%201.pdf"
    q = parse_qs(parsed.query)
    exp = int(q["exp"][0])
    assert time.time() < exp <= time.time() + 301
    mac = hmac.new(b"dl-secret", f"cpe/2026/cert 1.pdf\n{exp}".encode(), hashlib.sha256).digest()
    assert q["sig"][0] == base64.urlsafe_b64encode(mac).rstrip(b"=").decode()


def test_edge_download_requires_config(monkeypatch):
    from app.services.download_service import DownloadService

    svc = DownloadService()
    monkeypatch.setattr(svc.settings, "DOWNLOAD_LINK_MODE", "edge")
    monkeypatch.setattr(svc.settings, "DOWNLOAD_SECRET", "")
    with pytest.raises(ValueError):
        svc.generate_link("x")
