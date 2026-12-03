"""Survey opt-out: survey emails are never sent to someone who opted out, and
always carry the opt-out link (footer and one-click header)."""
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models.email_queue import EmailQueue, EmailQueueStatus
from app.models.email_template import EmailTemplate
from app.services.consent_service import (
    is_survey_template, make_survey_opt_out_token, make_withdraw_token,
    read_survey_opt_out_token, read_withdraw_token, set_survey_opt_out,
)
from app.services.email_service import SURVEY_OPT_OUT_MESSAGE, EmailService, append_privacy_footer
from tests.personal_data_seed import make_user

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("name,expected", [
    ("survey", True), ("SURVEY", True), ("survey_2027", True),
    ("surveys", False), ("post_survey", False), ("invite", False), ("", False), (None, False),
])
def test_is_survey_template(name, expected):
    assert is_survey_template(name) is expected


def test_tokens_are_not_interchangeable():
    """A withdraw-consent link can't opt someone out of surveys, and vice versa."""
    assert read_survey_opt_out_token(make_survey_opt_out_token(7)) == 7
    assert read_survey_opt_out_token(make_withdraw_token(7)) is None
    assert read_withdraw_token(make_survey_opt_out_token(7)) is None


def test_set_survey_opt_out_records_time_only_when_opting_out():
    user = SimpleNamespace(survey_opt_out=False, survey_opt_out_at=None)
    set_survey_opt_out(user, True)
    assert user.survey_opt_out is True and user.survey_opt_out_at is not None
    set_survey_opt_out(user, False)
    assert user.survey_opt_out is False and user.survey_opt_out_at is None


def test_footer_adds_survey_link_even_when_privacy_link_present():
    privacy = "https://cyberxredteam.org/privacy"
    survey = "https://portal.example/surveys/opt-out?token=abc"
    html = f'<html><body><a href="{privacy}">Privacy</a></body></html>'
    out_html, out_text = append_privacy_footer(html, "Hi", {"privacy_policy_url": privacy, "survey_opt_out_url": survey})
    assert out_html.count(privacy) == 1                    # not duplicated
    assert survey in out_html and "Stop survey emails" in out_html
    assert f"Stop survey emails: {survey}" in out_text


class _FakeClient:
    def __init__(self):
        self.sent = []

    def send(self, message):
        self.sent.append(message.get())
        return SimpleNamespace(status_code=202, headers={})


async def _survey_template(db):
    tmpl = EmailTemplate(name="survey", display_name="Survey", subject="How did it go?",
                         html_content="<html><body><p>Tell us</p></body></html>",
                         text_content="Tell us", is_active=True)
    db.add(tmpl)
    await db.commit()
    return tmpl


async def test_survey_not_sent_to_opted_out_user(db_session, monkeypatch):
    tmpl = await _survey_template(db_session)
    user = await make_user(db_session, "quiet@example.org", survey_opt_out=True)
    service = EmailService(db_session)
    fake = _FakeClient()
    monkeypatch.setattr(service, "client", fake)
    ok, message, message_id = await service._send_email_with_template(user, tmpl)
    assert (ok, message, message_id) == (False, SURVEY_OPT_OUT_MESSAGE, None)
    assert fake.sent == []


async def test_survey_carries_opt_out_link_and_header(db_session, monkeypatch):
    tmpl = await _survey_template(db_session)
    user = await make_user(db_session, "chatty@example.org")
    service = EmailService(db_session)
    fake = _FakeClient()
    monkeypatch.setattr(service, "client", fake)
    ok, _, _ = await service._send_email_with_template(user, tmpl)
    assert ok
    msg = fake.sent[0]
    html = next(c["value"] for c in msg["content"] if c["type"] == "text/html")
    assert "/surveys/opt-out?token=" in html and "Stop survey emails" in html
    assert "/surveys/opt-out?token=" in msg["headers"]["List-Unsubscribe"]
    assert msg["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"


async def test_non_survey_email_unaffected_by_opt_out(db_session, monkeypatch):
    tmpl = EmailTemplate(name="password", display_name="P", subject="S",
                         html_content="<body>x</body>", is_active=True)
    db_session.add(tmpl)
    user = await make_user(db_session, "quiet2@example.org", survey_opt_out=True)
    service = EmailService(db_session)
    fake = _FakeClient()
    monkeypatch.setattr(service, "client", fake)
    ok, _, _ = await service._send_email_with_template(user, tmpl)
    assert ok and len(fake.sent) == 1
    assert "/surveys/opt-out" not in str(fake.sent[0])


async def test_queued_survey_cancelled_after_opt_out(db_session, monkeypatch):
    """Queued before the person opted out: cancelled at send time, not failed or retried."""
    from app.services import email_queue_service as eqs

    await _survey_template(db_session)
    user = await make_user(db_session, "later@example.org")
    service = eqs.EmailQueueService(db_session)
    entry = await service.enqueue_email(user.id, "survey")
    user.survey_opt_out = True
    await db_session.commit()

    sends = []

    async def fake_send(self, *args, **kwargs):
        sends.append(args)
        return True, "sent", "m1"

    monkeypatch.setattr(EmailService, "send_email", fake_send)
    await service.process_batch(batch_size=10)

    row = (await db_session.execute(select(EmailQueue).where(EmailQueue.id == entry.id))).scalar_one()
    assert row.status == EmailQueueStatus.CANCELLED
    assert row.error_message == "Recipient opted out of surveys"
    assert sends == []
