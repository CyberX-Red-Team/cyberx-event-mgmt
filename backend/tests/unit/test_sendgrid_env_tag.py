"""Staging and production share one SendGrid account: every message is tagged
with custom arg env=<ENVIRONMENT>, and the portal's SendGrid webhook drops
events tagged for another environment (untagged ones predate tagging)."""
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.config import get_settings
from app.models.audit_log import EmailEvent
from app.models.email_template import EmailTemplate
from app.services.email_service import (
    CUSTOM_EMAIL_TEMPLATE,
    SENDGRID_ENV_ARG,
    SENDGRID_TEMPLATE_ARG,
    EmailService,
)
from tests.personal_data_seed import make_user

pytestmark = pytest.mark.asyncio


class _FakeClient:
    def __init__(self):
        self.sent = []

    def send(self, message):
        self.sent.append(message.get())
        return SimpleNamespace(status_code=202, headers={})


@pytest.mark.parametrize("engine,sendgrid_id", [("format", None), ("jinja", None), ("format", "d-dyn")])
async def test_every_send_path_tags_the_environment(db_session, monkeypatch, engine, sendgrid_id):
    monkeypatch.setattr(get_settings(), "ENVIRONMENT", "staging")
    tmpl = EmailTemplate(name=f"t_{engine}_{bool(sendgrid_id)}", display_name="T", subject="S",
                         html_content="<p>x</p>", engine=engine, sendgrid_template_id=sendgrid_id, is_active=True)
    db_session.add(tmpl)
    user = await make_user(db_session, f"tag-{engine}-{bool(sendgrid_id)}@example.org")
    service = EmailService(db_session)
    fake = _FakeClient()
    monkeypatch.setattr(service, "client", fake)
    ok, _, _ = await service._send_email_with_template(user, tmpl)
    assert ok
    assert fake.sent[0]["custom_args"] == {SENDGRID_ENV_ARG: "staging", SENDGRID_TEMPLATE_ARG: tmpl.name}


async def test_custom_email_is_tagged_custom(db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "ENVIRONMENT", "staging")
    user = await make_user(db_session, "tag-custom@example.org")
    service = EmailService(db_session)
    fake = _FakeClient()
    monkeypatch.setattr(service, "client", fake)
    ok, _, _ = await service.send_custom_email(user, "S", "<p>x</p>", "x")
    assert ok
    assert fake.sent[0]["custom_args"] == {SENDGRID_ENV_ARG: "staging", SENDGRID_TEMPLATE_ARG: CUSTOM_EMAIL_TEMPLATE}


async def test_webhook_keeps_own_and_untagged_events_only(client, db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "ENVIRONMENT", "production")
    monkeypatch.setattr(get_settings(), "SENDGRID_WEBHOOK_VERIFICATION_KEY", "")
    batch = [
        {"email": "p@example.org", "event": "delivered", "sg_event_id": "env-p", "env": "production",
         "template": "password_reset"},
        {"email": "s@example.org", "event": "delivered", "sg_event_id": "env-s", "env": "staging"},
        {"email": "u@example.org", "event": "delivered", "sg_event_id": "env-u"},
    ]
    resp = await client.post("/api/webhooks/sendgrid", json=batch)
    assert resp.status_code == 200
    stored = (await db_session.execute(
        select(EmailEvent.sendgrid_event_id).where(EmailEvent.sendgrid_event_id.in_(["env-p", "env-s", "env-u"]))
    )).scalars().all()
    assert sorted(stored) == ["env-p", "env-u"]
    assert (await db_session.execute(select(func.count()).select_from(EmailEvent).where(
        EmailEvent.sendgrid_event_id == "env-s"))).scalar() == 0
    names = dict((await db_session.execute(
        select(EmailEvent.sendgrid_event_id, EmailEvent.template_name).where(
            EmailEvent.sendgrid_event_id.in_(["env-p", "env-u"]))
    )).all())
    assert names == {"env-p": "password_reset", "env-u": None}
