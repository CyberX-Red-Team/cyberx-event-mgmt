"""Amazon SES delivery (EMAIL_PROVIDER=ses): raw MIME through SES v2 SendEmail.

The SES IAM users may only call ses:SendEmail as hello@ through their own
environment's configuration set, and IAM can't require that a set is named,
so the sender refuses to send without one (no set = no bounce/complaint events).
"""
import email
import time
from email import policy
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.config import Settings, get_settings
from app.models.audit_log import EmailEvent
from app.models.email_template import EmailTemplate
from app.services import email_delivery
from app.services.email_delivery import (
    OutgoingAttachment,
    OutgoingEmail,
    SesConfigError,
    SesSendError,
    SesSender,
    _RateLimiter,
    build_mime,
    ses_tag_value,
)
from app.services.email_service import EmailService, optional_email_vars
from tests.personal_data_seed import make_user

WITHDRAW = "https://portal.example/future-contact/withdraw?token=abc"


def _ses_settings(**overrides):
    base = dict(
        AWS_SES_ACCESS_KEY_ID="AKIATEST", AWS_SES_SECRET_ACCESS_KEY="secret",
        AWS_SES_REGION="us-east-2", AWS_SES_CONFIGURATION_SET="cyberx-staging",
        AWS_SES_MAX_SEND_RATE=0,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _email(**overrides):
    base = dict(
        from_email="hello@cyberxredteam.org", from_name="CyberX Red Team",
        to_email="success@simulator.amazonses.com", to_name="Pat Doe",
        subject="Your invitation", html="<p>Hello</p>", text="Hello",
        tags={"env": "staging", "template": "invite"},
    )
    base.update(overrides)
    return OutgoingEmail(**base)


def _parse(raw: bytes):
    return email.message_from_bytes(raw, policy=policy.default)


class _FakeSes:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def send_email(self, **params):
        self.calls.append(params)
        if self.error:
            raise self.error
        return {"MessageId": "0100018c-ses-message-id"}


# ---------------------------------------------------------------------- MIME

def test_mime_has_text_and_html_alternatives_and_addresses():
    msg = _parse(build_mime(_email()))
    assert msg["From"] == "CyberX Red Team <hello@cyberxredteam.org>"
    assert msg["To"] == "Pat Doe <success@simulator.amazonses.com>"
    assert msg["Subject"] == "Your invitation"
    assert msg["Message-ID"].endswith("@cyberxredteam.org>")
    assert msg.get_content_type() == "multipart/alternative"
    assert [p.get_content_type() for p in msg.iter_parts()] == ["text/plain", "text/html"]
    assert msg.get_body(("html",)).get_content().strip() == "<p>Hello</p>"
    assert msg.get_body(("plain",)).get_content().strip() == "Hello"


def test_mime_uses_crlf_line_endings():
    raw = build_mime(_email())
    assert b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")


def test_html_only_message():
    msg = _parse(build_mime(_email(text="")))
    assert msg.get_content_type() == "text/html"


def test_one_click_unsubscribe_headers_only_on_optional_mail():
    optional = _parse(build_mime(_email(unsubscribe_url=WITHDRAW)))
    assert optional["List-Unsubscribe"] == f"<{WITHDRAW}>"
    assert optional["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    essential = _parse(build_mime(_email()))
    assert essential["List-Unsubscribe"] is None and essential["List-Unsubscribe-Post"] is None


def test_attachment_is_carried_with_its_filename():
    msg = _parse(build_mime(_email(attachments=[OutgoingAttachment("wg0.conf", b"[Interface]\n", "text/plain")])))
    assert msg.get_content_type() == "multipart/mixed"
    atts = list(msg.iter_attachments())
    assert [a.get_filename() for a in atts] == ["wg0.conf"]
    assert atts[0].get_content() == "[Interface]\n"


def test_non_ascii_names_and_subject_are_encoded():
    raw = build_mime(_email(to_name="Zoë Ångström", subject="Café ☕ invite"))
    assert raw.isascii()
    msg = _parse(raw)
    assert msg["Subject"] == "Café ☕ invite"
    assert "Zoë Ångström" in msg["To"]


@pytest.mark.parametrize("field,value", [
    ("subject", "Hi\r\nBcc: victim@example.org"),
    ("to_name", "Pat\nBcc: victim@example.org"),
])
def test_header_injection_is_refused(field, value):
    with pytest.raises(ValueError):
        build_mime(_email(**{field: value}))


def test_tag_values_are_made_ses_safe():
    assert ses_tag_value("password_reset") == "password_reset"
    assert ses_tag_value("action needed: attendance!") == "action_needed__attendance_"
    assert ses_tag_value("") == "none"
    assert len(ses_tag_value("x" * 500)) == 256


# -------------------------------------------------------------------- sender

def test_from_address_keeps_the_display_name_encoded_for_ses():
    from email.header import decode_header, make_header
    from email.utils import parseaddr
    from app.services.email_delivery import ses_from_address
    assert ses_from_address(_email(from_name="")) == "hello@cyberxredteam.org"
    assert ses_from_address(_email(from_name='CyberX "Red" Team, Inc')) == \
        '"CyberX \\"Red\\" Team, Inc" <hello@cyberxredteam.org>'
    encoded = ses_from_address(_email(from_name="Équipe CyberX"))
    assert encoded.isascii()
    name, addr = parseaddr(encoded)
    assert addr == "hello@cyberxredteam.org" and str(make_header(decode_header(name))) == "Équipe CyberX"


def test_header_injection_in_the_sender_name_is_refused():
    with pytest.raises(ValueError):
        SesSender(_ses_settings()).request(_email(from_name="CyberX\r\nBcc: victim@example.org"))


def test_request_always_names_the_configuration_set_and_tags():
    params = SesSender(_ses_settings()).request(_email())
    assert params["ConfigurationSetName"] == "cyberx-staging"
    # SES replaces the raw From header with FromEmailAddress, so it carries the name.
    assert params["FromEmailAddress"] == "CyberX Red Team <hello@cyberxredteam.org>"
    assert params["Destination"] == {"ToAddresses": ["success@simulator.amazonses.com"]}
    assert params["EmailTags"] == [{"Name": "env", "Value": "staging"}, {"Name": "template", "Value": "invite"}]
    assert _parse(params["Content"]["Raw"]["Data"])["Subject"] == "Your invitation"


@pytest.mark.parametrize("missing", ["AWS_SES_CONFIGURATION_SET", "AWS_SES_ACCESS_KEY_ID", "AWS_SES_SECRET_ACCESS_KEY"])
async def test_missing_setting_refuses_to_send(missing):
    fake = _FakeSes()
    with pytest.raises(SesConfigError, match=missing):
        await SesSender(_ses_settings(**{missing: ""}), client=fake).send(_email())
    assert fake.calls == []


async def test_send_returns_the_ses_message_id():
    fake = _FakeSes()
    assert await SesSender(_ses_settings(), client=fake).send(_email()) == "0100018c-ses-message-id"
    assert len(fake.calls) == 1


async def test_sandbox_builds_but_does_not_send():
    fake = _FakeSes()
    assert await SesSender(_ses_settings(), client=fake).send(_email(sandbox=True)) is None
    assert fake.calls == []


async def test_ses_errors_name_the_error_code():
    from botocore.exceptions import ClientError
    err = ClientError({"Error": {"Code": "MessageRejected", "Message": "Email address is not verified."}}, "SendEmail")
    with pytest.raises(SesSendError, match="MessageRejected"):
        await SesSender(_ses_settings(), client=_FakeSes(error=err)).send(_email())


async def test_sendgrid_dynamic_templates_are_refused():
    with pytest.raises(SesSendError, match="dynamic templates"):
        await SesSender(_ses_settings(), client=_FakeSes()).send(_email(sendgrid_template_id="d-123"))


async def test_rate_limiter_spaces_sends():
    limiter = _RateLimiter()
    start = time.monotonic()
    for _ in range(3):
        await limiter.wait(20)  # 50 ms apart
    assert time.monotonic() - start >= 0.09


def test_email_provider_typo_is_rejected():
    with pytest.raises(ValidationError, match="EMAIL_PROVIDER"):
        Settings(EMAIL_PROVIDER="amazon")
    assert Settings(EMAIL_PROVIDER=" SES ").EMAIL_PROVIDER == "ses"


# ------------------------------------------------- end to end through EmailService

@pytest.fixture
def ses(monkeypatch):
    s = get_settings()
    for key, value in dict(
        EMAIL_PROVIDER="ses", ENVIRONMENT="staging", SENDGRID_FROM_EMAIL="hello@cyberxredteam.org",
        SENDGRID_FROM_NAME="CyberX Red Team", AWS_SES_ACCESS_KEY_ID="AKIATEST",
        AWS_SES_SECRET_ACCESS_KEY="secret", AWS_SES_CONFIGURATION_SET="cyberx-staging",
        AWS_SES_MAX_SEND_RATE=0, SENDGRID_SANDBOX_MODE=False, EMAIL_SANDBOX_MODE=False,
        TEST_EMAIL_OVERRIDE="",
    ).items():
        monkeypatch.setattr(s, key, value)
    fake = _FakeSes()
    monkeypatch.setattr(email_delivery, "_ses_client", lambda settings: fake)
    return fake


@pytest.mark.asyncio
async def test_template_email_goes_through_ses_with_tags_and_unsubscribe(db_session, ses):
    tmpl = EmailTemplate(name="announcement_ses", display_name="A", subject="News for {first_name}",
                         html_content="<body><p>Hi {first_name}</p></body>", text_content="Hi {first_name}",
                         is_active=True)
    db_session.add(tmpl)
    user = await make_user(db_session, "ses-optional@example.org", "Pat", "Doe")
    service = EmailService(db_session)
    service.client = None  # SendGrid must not be touched

    ok, _, message_id = await service._send_email_with_template(user, tmpl, custom_vars=optional_email_vars(user))

    assert ok and message_id == "0100018c-ses-message-id"
    params = ses.calls[0]
    assert params["ConfigurationSetName"] == "cyberx-staging"
    assert params["EmailTags"] == [{"Name": "env", "Value": "staging"}, {"Name": "template", "Value": "announcement_ses"}]
    msg = _parse(params["Content"]["Raw"]["Data"])
    assert msg["Subject"] == "News for Pat"
    assert msg["To"] == "Pat Doe <ses-optional@example.org>"
    assert msg["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert "Privacy Policy" in msg.get_body(("html",)).get_content()
    stored = (await db_session.execute(select(EmailEvent).where(EmailEvent.email_to == "ses-optional@example.org"))).scalar_one()
    assert stored.event_type == "sent" and stored.sendgrid_message_id == "0100018c-ses-message-id"


@pytest.mark.asyncio
async def test_custom_email_goes_through_ses(db_session, ses):
    user = await make_user(db_session, "ses-custom@example.org", "Ada", "Adult")
    ok, _, _ = await EmailService(db_session).send_custom_email(user, "Hello", "<p>x</p>", "x")
    assert ok
    assert ses.calls[0]["EmailTags"][1] == {"Name": "template", "Value": "custom"}
    assert _parse(ses.calls[0]["Content"]["Raw"]["Data"])["List-Unsubscribe"] is None


@pytest.mark.asyncio
async def test_ses_failure_is_logged_as_a_failed_send(db_session, ses, monkeypatch):
    monkeypatch.setattr(get_settings(), "AWS_SES_CONFIGURATION_SET", "")
    tmpl = EmailTemplate(name="ses_fail", display_name="F", subject="S", html_content="<p>x</p>", is_active=True)
    db_session.add(tmpl)
    user = await make_user(db_session, "ses-fail@example.org")
    ok, message, _ = await EmailService(db_session)._send_email_with_template(user, tmpl)
    assert not ok and "AWS_SES_CONFIGURATION_SET" in message
    assert ses.calls == []
    stored = (await db_session.execute(select(EmailEvent).where(EmailEvent.email_to == "ses-fail@example.org"))).scalar_one()
    assert stored.event_type == "failed"


@pytest.mark.asyncio
async def test_sandbox_mode_sends_nothing_through_ses(db_session, ses, monkeypatch):
    monkeypatch.setattr(get_settings(), "EMAIL_SANDBOX_MODE", True)
    tmpl = EmailTemplate(name="ses_sandbox", display_name="S", subject="S", html_content="<p>x</p>", is_active=True)
    db_session.add(tmpl)
    user = await make_user(db_session, "ses-sandbox@example.org")
    ok, _, message_id = await EmailService(db_session)._send_email_with_template(user, tmpl)
    assert ok and message_id is None
    assert ses.calls == []
