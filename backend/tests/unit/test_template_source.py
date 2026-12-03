"""Repo-synced templates: read-only guard, Duplicate makes a local Jinja copy,
source fields in the API, default contact/logo variables, and the SendGrid
import leaving synced templates alone."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from app.config import get_settings
from app.models.email_template import EmailTemplate
from app.services.email_service import EMAIL_LOGO_PATH, EmailService, RepoManagedTemplateError
from tests.personal_data_seed import make_user

pytestmark = pytest.mark.asyncio

COMMIT = "8436aef0000000000000000000000000deadbeef"


async def _synced(db, **kw):
    t = EmailTemplate(name=kw.pop("name", "sg_hacker_theme_invite"), display_name="Invite", subject="{{ event_name }} Invitation",
                      html_content="<p>{{ first_name }}</p>", engine="jinja", source_commit=COMMIT, is_active=True, **kw)
    db.add(t)
    await db.commit()
    await db.refresh(t)
    return t


async def test_guard_refuses_content_changes_to_synced_template(db_session):
    t = await _synced(db_session)
    service = EmailService(db_session)
    with pytest.raises(RepoManagedTemplateError) as exc:
        await service.update_template(t.id, html_content="<p>hand edit</p>", subject=t.subject)
    assert exc.value.fields == ["html_content"]
    with pytest.raises(RepoManagedTemplateError):
        await service.update_template(t.id, sendgrid_template_id="d-reattach")


async def test_guard_allows_unchanged_save_and_active_toggle(db_session):
    t = await _synced(db_session)
    service = EmailService(db_session)
    same = await service.update_template(t.id, subject=t.subject, html_content=t.html_content, is_active=False)
    assert same.is_active is False


async def test_local_templates_still_editable(db_session):
    t = EmailTemplate(name="announcement", display_name="A", subject="S", html_content="x", is_active=True)
    db_session.add(t)
    await db_session.commit()
    updated = await EmailService(db_session).update_template(t.id, html_content="y")
    assert updated.html_content == "y"


async def test_api_returns_409_for_synced_edit_and_exposes_source(authenticated_admin_client, db_session):
    t = await _synced(db_session)
    resp = await authenticated_admin_client.put(f"/api/email/templates/{t.id}", json={"html_content": "<p>x</p>"})
    assert resp.status_code == 409 and "event-email-templates" in resp.json()["detail"]
    listing = (await authenticated_admin_client.get("/api/email/templates")).json()
    row = next(x for x in listing if x["id"] == t.id)
    assert (row["engine"], row["source_commit"]) == ("jinja", COMMIT) and row["synced_at"] is None
    detail = (await authenticated_admin_client.get(f"/api/email/templates/{t.id}")).json()
    assert detail["source_commit"] == COMMIT


async def test_duplicate_is_a_local_jinja_copy(db_session):
    t = await _synced(db_session)
    copy = await EmailService(db_session).duplicate_template(t.id, "invite_copy")
    assert (copy.engine, copy.source_commit, copy.sendgrid_template_id) == ("jinja", None, None)
    edited = await EmailService(db_session).update_template(copy.id, html_content="<p>mine</p>")
    assert edited.html_content == "<p>mine</p>"


async def test_default_contact_and_logo_variables(db_session):
    user = await make_user(db_session, "vars@example.org")
    v = EmailService(db_session)._template_vars(user)
    s = get_settings()
    assert v["contact_url"] == f"mailto:{s.PRIVACY_CONTACT_EMAIL}"
    assert v["logo_url"] == f"{s.FRONTEND_URL}{EMAIL_LOGO_PATH}"
    assert EmailService(db_session)._template_vars(user, {"logo_url": "https://x/l.png"})["logo_url"] == "https://x/l.png"


def test_logo_file_is_a_png():
    logo = Path(__file__).resolve().parents[3] / "frontend" / "static" / EMAIL_LOGO_PATH.removeprefix("/static/")
    assert logo.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


async def test_sendgrid_bulk_import_skips_synced_template(db_session, monkeypatch):
    """'Sync from SendGrid' can't turn a repo-synced template back into a SendGrid one."""
    t = await _synced(db_session, description="Imported from SendGrid template ID: d-caee")
    service = EmailService(db_session)

    async def fake_fetch():
        return True, "ok", [{"sendgrid_id": "d-caee", "name": "hacker-theme-invite"}]

    monkeypatch.setattr(service, "fetch_sendgrid_templates", fake_fetch)
    imported, skipped, failed, _ = await service.sync_sendgrid_templates()
    assert (imported, skipped) == (0, 1)
    await db_session.refresh(t)
    assert (t.engine, t.sendgrid_template_id, t.html_content) == ("jinja", None, "<p>{{ first_name }}</p>")


def test_workflow_logo_migration_only_removes_sendgrid_urls(tmp_path):
    path = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "20261203_030000_workflow_logo_from_portal.py"
    spec = importlib.util.spec_from_file_location("logo_mig", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    engine = sa.create_engine(f"sqlite:///{tmp_path}/m.db")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE email_workflows (id INTEGER PRIMARY KEY, custom_vars TEXT)"))
        rows = {
            1: {"logo_url": "http://cdn.mcauto-images-production.sendgrid.net/x/280x279.png", "org_address": "A"},
            2: {"logo_url": "https://example.org/own-logo.png"},
            3: {"org_address": "B"},
        }
        for i, v in rows.items():
            conn.execute(sa.text("INSERT INTO email_workflows VALUES (:i, :v)"), {"i": i, "v": json.dumps(v)})
        conn.execute(sa.text("INSERT INTO email_workflows VALUES (4, NULL)"))
        mod.op = SimpleNamespace(get_bind=lambda: conn)
        mod.upgrade()
        got = {i: (json.loads(v) if v else None) for i, v in conn.execute(sa.text("SELECT id, custom_vars FROM email_workflows"))}
    assert got[1] == {"org_address": "A"}
    assert got[2] == {"logo_url": "https://example.org/own-logo.png"}
    assert got[3] == {"org_address": "B"} and got[4] is None
