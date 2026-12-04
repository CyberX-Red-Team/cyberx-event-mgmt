"""Sender identification (CAN-SPAM / CASL): settings.ORG_ADDRESS appears only on
optional emails (those with an opt-out link): as {{org_address}} and as a footer
line unless the email already shows it. Essential emails (password reset, ...)
leave it blank."""
from types import SimpleNamespace

import pytest

from app.config import get_settings
from app.models.email_template import EmailTemplate
from app.services.email_service import EmailService, append_privacy_footer
from tests.personal_data_seed import make_user

ADDRESS = "123 Example St, Springfield, MD 00000"
WITHDRAW = "https://portal.example/future-contact/withdraw?token=t"


@pytest.fixture
def org(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "ORG_NAME", "CyberX Red Team")
    monkeypatch.setattr(s, "ORG_ADDRESS", ADDRESS)
    return s


def test_footer_adds_name_and_address(org):
    html, text = append_privacy_footer("<html><body><p>Hi</p></body></html>", "Hi",
                                       {"future_contact_withdraw_url": WITHDRAW})
    assert f"CyberX Red Team · {ADDRESS}" in html
    assert html.index(ADDRESS) < html.index("</body>")
    assert text.endswith(f"CyberX Red Team · {ADDRESS}")


def test_footer_does_not_repeat_an_address_the_template_shows(org):
    body = f"<html><body><p>CyberX Red Team<br>{ADDRESS}</p></body></html>"
    html, text = append_privacy_footer(body, f"CyberX Red Team\n{ADDRESS}", {"future_contact_withdraw_url": WITHDRAW})
    assert html.count(ADDRESS) == 1 and text.count(ADDRESS) == 1


def test_address_line_alone_when_links_are_present(org):
    privacy = get_settings().PRIVACY_POLICY_URL
    body = f'<html><body><a href="{privacy}">Privacy</a> <a href="{WITHDRAW}">Stop</a></body></html>'
    html, _ = append_privacy_footer(body, "", {"future_contact_withdraw_url": WITHDRAW})
    assert ADDRESS in html and "How we use your information" not in html


def test_no_address_line_without_an_opt_out_link(org):
    html, text = append_privacy_footer("<html><body></body></html>", "Hi", {})
    assert ADDRESS not in html and ADDRESS not in text


def test_no_address_line_when_unset(monkeypatch):
    monkeypatch.setattr(get_settings(), "ORG_ADDRESS", "")
    html, text = append_privacy_footer("<html><body></body></html>", "Hi", {})
    assert "·" not in text and "CyberX Red Team" not in html


class _FakeClient:
    def __init__(self):
        self.sent = []

    def send(self, message):
        self.sent.append(message.get())
        return SimpleNamespace(status_code=202, headers={})


async def _send(db_session, monkeypatch, name, custom_vars=None):
    tmpl = EmailTemplate(name=name, display_name="T", subject="S", engine="jinja", is_active=True,
                         html_content="<html><body><p>CyberX Red Team<br>[{{ org_address }}]</p></body></html>")
    db_session.add(tmpl)
    user = await make_user(db_session, f"{name}@example.org")
    service = EmailService(db_session)
    fake = _FakeClient()
    monkeypatch.setattr(service, "client", fake)
    ok, _, _ = await service._send_email_with_template(user, tmpl, custom_vars=custom_vars)
    assert ok
    return next(c["value"] for c in fake.sent[0]["content"] if c["type"] == "text/html")


@pytest.mark.asyncio
async def test_essential_email_has_no_address(db_session, monkeypatch, org):
    html = await _send(db_session, monkeypatch, "password_reset_t")
    assert "[]" in html and ADDRESS not in html


@pytest.mark.asyncio
async def test_optional_emails_get_the_address(db_session, monkeypatch, org):
    survey = await _send(db_session, monkeypatch, "survey")
    assert f"[{ADDRESS}]" in survey and survey.count(ADDRESS) == 1
    announcement = await _send(db_session, monkeypatch, "announcement_t",
                               {"future_contact_withdraw_url": WITHDRAW, "__privacy_footer": True})
    assert f"[{ADDRESS}]" in announcement and announcement.count(ADDRESS) == 1


@pytest.mark.asyncio
async def test_default_variable_is_blank_and_override_wins(db_session, org):
    user = await make_user(db_session, "org@example.org")
    service = EmailService(db_session)
    assert service._template_vars(user)["org_address"] == ""
    assert service._template_vars(user, {"org_address": "PO Box 1"})["org_address"] == "PO Box 1"


def test_workflow_migration_drops_org_address_overrides(tmp_path):
    import importlib.util
    import json
    from pathlib import Path
    from types import SimpleNamespace

    import sqlalchemy as sa

    path = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "20261203_040000_workflow_org_address_from_settings.py"
    spec = importlib.util.spec_from_file_location("org_mig", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    engine = sa.create_engine(f"sqlite:///{tmp_path}/m.db")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE email_workflows (id INTEGER PRIMARY KEY, custom_vars TEXT)"))
        rows = {1: {"org_address": "Old St // Town MD", "x": 1}, 2: {"org_address": "PO Box 9"}, 3: {"x": 2}}
        for i, v in rows.items():
            conn.execute(sa.text("INSERT INTO email_workflows VALUES (:i, :v)"), {"i": i, "v": json.dumps(v)})
        conn.execute(sa.text("INSERT INTO email_workflows VALUES (4, NULL)"))
        mod.op = SimpleNamespace(get_bind=lambda: conn)
        mod.upgrade()
        got = {i: (json.loads(v) if v else None) for i, v in conn.execute(sa.text("SELECT id, custom_vars FROM email_workflows"))}
    assert got == {1: {"x": 1}, 2: {}, 3: {"x": 2}, 4: None}
