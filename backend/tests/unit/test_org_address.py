"""Sender identification (CAN-SPAM / CASL): settings.ORG_ADDRESS is the default
{{org_address}} for every template and is added to the footer of optional emails
(announcements, surveys) unless the email already shows it."""
import pytest

from app.config import get_settings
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
    html, text = append_privacy_footer(body, f"CyberX Red Team\n{ADDRESS}", {})
    assert html.count(ADDRESS) == 1 and text.count(ADDRESS) == 1


def test_address_line_alone_when_links_are_present(org):
    privacy = get_settings().PRIVACY_POLICY_URL
    body = f'<html><body><a href="{privacy}">Privacy</a> <a href="{WITHDRAW}">Stop</a></body></html>'
    html, _ = append_privacy_footer(body, "", {"future_contact_withdraw_url": WITHDRAW})
    assert ADDRESS in html and "How we use your information" not in html


def test_no_address_line_when_unset(monkeypatch):
    monkeypatch.setattr(get_settings(), "ORG_ADDRESS", "")
    html, text = append_privacy_footer("<html><body></body></html>", "Hi", {})
    assert "·" not in text and "CyberX Red Team" not in html


@pytest.mark.asyncio
async def test_org_address_is_a_default_template_variable(db_session, org):
    user = await make_user(db_session, "org@example.org")
    service = EmailService(db_session)
    assert service._template_vars(user)["org_address"] == ADDRESS
    # A workflow's own value still wins.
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
