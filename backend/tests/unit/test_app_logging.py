"""App log records must reach stdout (Cloudflare's container logs).

logging.basicConfig did nothing because importing the routes first attaches a
handler to the root logger (internal.py's job-error collector), so every app
log line was dropped. The admin log viewer's data endpoint lived under
/api/internal/*, which the edge Worker answers with 404.
"""
import io
import logging

import pytest

import app.main as main


def _stdout_handlers():
    return [h for h in logging.getLogger().handlers if getattr(h, "_cyberx_stdout", False)]


def test_app_errors_reach_the_stdout_handler(monkeypatch):
    handlers = _stdout_handlers()
    assert len(handlers) == 1
    buf = io.StringIO()
    monkeypatch.setattr(handlers[0], "stream", buf)
    logging.getLogger("app.services.digitalocean_service").error("Failed to create DigitalOcean droplet: 422")
    assert "Failed to create DigitalOcean droplet: 422" in buf.getvalue()
    assert " - ERROR - " in buf.getvalue()


def test_info_is_kept_and_configuring_again_adds_no_duplicate():
    main.configure_app_logging()
    main.configure_app_logging()
    assert len(_stdout_handlers()) == 1
    assert logging.getLogger().getEffectiveLevel() <= logging.INFO


@pytest.mark.asyncio
async def test_log_viewer_data_is_under_admin_not_internal(authenticated_admin_client):
    resp = await authenticated_admin_client.get("/api/admin/logs?n=5")
    assert resp.status_code == 200 and "logs" in resp.json()
    assert (await authenticated_admin_client.get("/api/internal/logs?n=5")).status_code == 404
