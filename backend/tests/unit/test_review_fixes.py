"""Regression tests for the code-review fixes on the migration branch."""
import logging

import pytest
from pydantic import ValidationError

from app.api.routes import internal
from app.config import Settings, get_settings
from app.tasks.registry import JOBS, JobSpec

SECRET = "internal-test-secret"
HEADERS = {internal.AUTH_HEADER: SECRET}


def _settings(**kw):
    return Settings(DATABASE_URL="postgresql://u:p@h/db", SECRET_KEY="x", **kw)


# ---------------------------------------------------------- #6 SCHEDULER_MODE

@pytest.mark.parametrize("value,expected", [("external", "external"), (" External ", "external"), ("APSCHEDULER", "apscheduler")])
def test_scheduler_mode_normalized(value, expected):
    assert _settings(SCHEDULER_MODE=value).SCHEDULER_MODE == expected


@pytest.mark.parametrize("value", ["extrenal", "cron", ""])
def test_scheduler_mode_typo_fails_at_startup(value):
    with pytest.raises(ValidationError):
        _settings(SCHEDULER_MODE=value)


# -------------------------------------------------------- #8 SIDECAR_PROVIDER

def test_sidecar_provider_cloudflare_refused_until_implemented():
    with pytest.raises(ValidationError, match="not implemented"):
        _settings(SIDECAR_PROVIDER="cloudflare")
    with pytest.raises(ValidationError):
        _settings(SIDECAR_PROVIDER="rendr")
    assert _settings(SIDECAR_PROVIDER=" Render ").SIDECAR_PROVIDER == "render"


async def test_cloudflare_stub_never_reports_fake_success():
    from app.services.sidecar_manager import CloudflareSidecarManager

    mgr = CloudflareSidecarManager()
    for call in (mgr.stop_gotenberg(), mgr.stop_service("x")):
        with pytest.raises(NotImplementedError):
            await call


# ------------------------------------------------ #4 jobs that swallow errors

@pytest.fixture
def secret(monkeypatch):
    monkeypatch.setattr(get_settings(), "INTERNAL_API_SECRET", SECRET)
    runs = []

    async def record(name, ok, duration_ms, error):
        runs.append((name, ok, error))

    monkeypatch.setattr(internal, "_record_run", record)
    internal._job_locks.clear()
    return runs


async def test_job_that_logs_errors_is_reported(client, secret, monkeypatch):
    async def swallowing_job():
        try:
            raise ConnectionError("database unreachable")
        except Exception:
            logging.getLogger("app.services.instance_sync_scheduler").error("Error during scheduled instance sync")

    monkeypatch.setitem(JOBS, "instance_full_sync", JobSpec("instance_full_sync", swallowing_job, True, "t"))
    resp = await client.post("/api/internal/jobs/instance_full_sync", headers=HEADERS)
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "errors" and body["errors"] == 1
    assert body["error_loggers"] == ["app.services.instance_sync_scheduler"]
    assert "unreachable" not in resp.text  # messages are not echoed back
    assert secret == [("instance_full_sync", False, "1 error log(s)")]


async def test_clean_job_is_ok_and_other_tasks_errors_dont_leak(client, secret, monkeypatch):
    async def clean_job():
        logging.getLogger("app.tasks.x").warning("just a warning")

    monkeypatch.setitem(JOBS, "session_cleanup", JobSpec("session_cleanup", clean_job, False, "t"))
    # An ERROR logged outside any job context must not be attributed to a job.
    logging.getLogger("app.elsewhere").error("unrelated request failed")
    resp = await client.post("/api/internal/jobs/session_cleanup", headers=HEADERS)
    assert resp.json()["status"] == "ok"
    assert secret == [("session_cleanup", True, None)]


# ------------------------------------- #2 container env covers every setting

def test_container_env_keys_cover_every_setting():
    """cloudflare/workers/portal/src/env.ts must pass every Settings field to the container."""
    import re
    from pathlib import Path

    src = (Path(__file__).resolve().parents[3] / "cloudflare" / "workers" / "portal" / "src" / "env.ts").read_text()
    block = src.split("CONTAINER_ENV_KEYS = [", 1)[1].split("] as const", 1)[0]
    keys = set(re.findall(r'"([A-Z][A-Z0-9_]*)"', block))
    fields = set(Settings.model_fields)
    container_only = {"RUN_MIGRATIONS_ON_START", "GIT_COMMIT", "FORWARDED_ALLOW_IPS"}
    assert fields - keys == set(), f"settings missing from CONTAINER_ENV_KEYS: {sorted(fields - keys)}"
    assert keys - fields - container_only == set(), f"unknown keys: {sorted(keys - fields - container_only)}"
