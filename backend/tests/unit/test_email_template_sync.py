"""Templates synced from the event-email-templates repo: sandboxed Jinja rendering,
the portal render path, and the CI sync API (auth, validation, upsert, audit)."""
import hashlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.config import get_settings
from app.models.audit_log import AuditLog
from app.models.email_template import EmailTemplate
from app.models.service_api_key import ServiceAPIKey
from app.services import email_jinja
from app.services.email_service import EmailService
from tests.personal_data_seed import make_user

pytestmark = pytest.mark.asyncio

COMMIT = "0123456789abcdef0123456789abcdef01234567"


# ----------------------------------------------------------------- renderer

def test_render_escapes_html_but_not_subject_or_text():
    s, h, t = email_jinja.render("Hi {{ name }}", "<p>{{ name }}</p>", "Hi {{ name }}", {"name": "<b>Al & Bo</b>"})
    assert h == "<p>&lt;b&gt;Al &amp; Bo&lt;/b&gt;</p>"
    assert s == "Hi <b>Al & Bo</b>" and t == "Hi <b>Al & Bo</b>"


def test_missing_variables_render_empty_like_handlebars():
    _, h, _ = email_jinja.render("", "[{{ nope }}][{{ nope.deeper }}][{% if nope %}x{% endif %}]", None, {})
    assert h == "[][][]"


def test_if_and_for():
    _, h, _ = email_jinja.render(
        "", "{% if venue_room %}Room {{ venue_room }}{% endif %}|{% for r in items %}<li>{{ r }}</li>{% endfor %}",
        None, {"venue_room": "B12", "items": ["a", "b"]})
    assert h == "Room B12|<li>a</li><li>b</li>"


@pytest.mark.parametrize("source", [
    "{% for x in %}",          # syntax error
    "{{ x | nosuchfilter }}",  # unknown filter
    "{% if x %}unclosed",
])
def test_validate_reports_syntax_problems(source):
    problems = email_jinja.validate("ok", source, None, {"x": 1})
    assert problems and problems[0].startswith("html")


@pytest.mark.parametrize("source", [
    "{{ ''.__class__.__mro__ }}",
    "{{ cycler.__init__.__globals__ }}",
    "{{ x.__class__.__subclasses__() }}",
    "{% if x.__class__ %}y{% endif %}",
])
def test_sandbox_refuses_python_internals(source):
    """Rejected at validation, and raises (never renders) if sent."""
    from jinja2.exceptions import SecurityError
    assert email_jinja.validate("ok", source, None, {"x": 1})
    with pytest.raises(SecurityError):
        email_jinja.render("", source, None, {"x": 1})


def test_validate_passes_good_template():
    assert email_jinja.validate("{{ event_name }} Invitation", "<p>{{ first_name }}</p>", "Hi", {}) == []


# -------------------------------------------------------------- render path

class _FakeClient:
    def __init__(self):
        self.sent = []

    def send(self, message):
        self.sent.append(message.get())
        return SimpleNamespace(status_code=202, headers={})


async def test_jinja_template_rendered_by_portal_even_with_sendgrid_id(db_session, monkeypatch):
    tmpl = EmailTemplate(name="sg_hacker_theme_invite", display_name="Invite", subject="{{ event_name }} Invitation",
                         html_content="<html><body><p>Hi {{ first_name }}, user {{ username }}</p>"
                                      "{% if event_name %}<p>{{ event_name }}</p>{% endif %}</body></html>",
                         engine="jinja", sendgrid_template_id="d-should-be-ignored", is_active=True)
    db_session.add(tmpl)
    user = await make_user(db_session, "ren@example.org", "Ren", pandas_username="ren01")
    await db_session.commit()
    service = EmailService(db_session)
    fake = _FakeClient()
    monkeypatch.setattr(service, "client", fake)
    ok, _, _ = await service._send_email_with_template(user, tmpl, custom_vars={"event_name": "CyberX 2027"})
    assert ok
    msg = fake.sent[0]
    assert "template_id" not in msg                          # not a SendGrid dynamic template send
    assert msg["subject"] == "CyberX 2027 Invitation"
    html = next(c["value"] for c in msg["content"] if c["type"] == "text/html")
    assert "Hi Ren, user ren01" in html and "<p>CyberX 2027</p>" in html


async def test_template_vars_match_what_sendgrid_received(db_session):
    """Portal-rendered Jinja gets the same variable set as SendGrid dynamic templates."""
    user = await make_user(db_session, "same@example.org", "Sam", pandas_username="sam01")
    service = EmailService(db_session)
    v = service._template_vars(user, {"event_name": "E", "role": "should-not-override"})
    assert v["username"] == "sam01" and v["event_name"] == "E"
    assert v["role"] != "should-not-override"                # computed role wins
    assert v["privacy_policy_url"] == get_settings().PRIVACY_POLICY_URL


# --------------------------------------------------------------------- API

URL = "/api/email-templates/sync/{}"


async def _key(db, token="cxk_test_sync_token", scopes=("email_templates.write",), expires_at=None, active=True):
    db.add(ServiceAPIKey(name="ci-templates", key_hash=hashlib.sha256(token.encode()).hexdigest(),
                         key_prefix=token[:8], scopes=list(scopes), is_active=active, expires_at=expires_at))
    await db.commit()
    return {"Authorization": f"Bearer {token}"}


def _body(**kw):
    return {"html_content": "<p>Hi {{ first_name }}</p>", "subject": "Hello {{ first_name }}",
            "source_commit": COMMIT, **kw}


async def test_sync_requires_scoped_db_key(client, db_session, monkeypatch):
    assert (await client.put(URL.format("t_one"), json=_body())).status_code == 422          # no header
    assert (await client.put(URL.format("t_one"), json=_body(),
                             headers={"Authorization": "Bearer nope"})).status_code == 401
    no_scope = await _key(db_session, token="cxk_bot_only", scopes=("bot.verify",))
    assert (await client.put(URL.format("t_one"), json=_body(), headers=no_scope)).status_code == 403
    expired = await _key(db_session, token="cxk_expired", expires_at=datetime.now(timezone.utc) - timedelta(days=1))
    assert (await client.put(URL.format("t_one"), json=_body(), headers=expired)).status_code == 401
    inactive = await _key(db_session, token="cxk_inactive", active=False)
    assert (await client.put(URL.format("t_one"), json=_body(), headers=inactive)).status_code == 401
    # The legacy BOT_API_KEY env fallback has every scope elsewhere; not here.
    monkeypatch.setattr(get_settings(), "BOT_API_KEY", "env-bot-key")
    assert (await client.put(URL.format("t_one"), json=_body(),
                             headers={"Authorization": "Bearer env-bot-key"})).status_code == 401
    assert (await db_session.execute(select(EmailTemplate).where(EmailTemplate.name == "t_one"))).scalar_one_or_none() is None


async def test_sync_creates_then_updates_and_reports_changes(client, db_session):
    h = await _key(db_session)
    first = await client.put(URL.format("t_new"), json=_body(display_name="New one"), headers=h)
    assert first.status_code == 200 and first.json()["created"] is True
    again = await client.put(URL.format("t_new"), json=_body(display_name="New one"), headers=h)
    assert again.status_code == 200 and again.json()["created"] is False and again.json()["changed"] == []
    # Subject omitted on update: kept.
    upd = await client.put(URL.format("t_new"), json={"html_content": "<p>v2 {{ first_name }}</p>",
                                                      "source_commit": "abcdef1"}, headers=h)
    assert upd.json()["changed"] == ["html_content"]
    db_session.expire_all()
    row = (await db_session.execute(select(EmailTemplate).where(EmailTemplate.name == "t_new"))).scalar_one()
    assert (row.subject, row.engine, row.source_commit, row.display_name) == (
        "Hello {{ first_name }}", "jinja", "abcdef1", "New one")
    assert row.synced_at is not None
    audits = (await db_session.execute(select(AuditLog).where(AuditLog.action == "EMAIL_TEMPLATE_SYNCED"))).scalars().all()
    assert len(audits) == 2                                   # create + change; the no-op isn't logged
    assert audits[0].details["client"] == "ci-templates"


async def test_sync_takes_over_a_sendgrid_template(client, db_session):
    db_session.add(EmailTemplate(name="sg_hacker_theme_invite", display_name="Invite", subject="{{event_name}} Invitation",
                                 html_content="old", sendgrid_template_id="d-caee", is_active=True))
    await db_session.commit()
    h = await _key(db_session)
    resp = await client.put(URL.format("sg_hacker_theme_invite"),
                            json={"html_content": "<p>{{ first_name }}</p>", "source_commit": COMMIT}, headers=h)
    assert resp.status_code == 200
    assert set(resp.json()["changed"]) == {"engine", "html_content", "sendgrid_template_id"}
    db_session.expire_all()
    row = (await db_session.execute(select(EmailTemplate).where(EmailTemplate.name == "sg_hacker_theme_invite"))).scalar_one()
    assert row.sendgrid_template_id is None and row.engine == "jinja"
    assert row.subject == "{{event_name}} Invitation"         # kept


async def test_sync_rejects_broken_template_and_missing_subject(client, db_session):
    h = await _key(db_session)
    bad = await client.put(URL.format("t_bad"), json=_body(html_content="{{ ''.__class__.__mro__ }}"), headers=h)
    assert bad.status_code == 422 and bad.json()["detail"]["problems"]
    nosubject = await client.put(URL.format("t_bad"), json=_body(subject=None), headers=h)
    assert nosubject.status_code == 422
    assert (await db_session.execute(select(EmailTemplate).where(EmailTemplate.name == "t_bad"))).scalar_one_or_none() is None


@pytest.mark.parametrize("name", ["Has-Caps", "dash-name", "a" * 101, "dot.name"])
async def test_sync_rejects_bad_names(client, db_session, name):
    h = await _key(db_session)
    assert (await client.put(URL.format(name), json=_body(), headers=h)).status_code in (404, 422)


def test_sync_path_is_csrf_exempt():
    from app.main import csrf_exempt_urls
    assert "/api/email-templates/sync/*" in csrf_exempt_urls
