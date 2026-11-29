"""Keycloak webhook: signature checks and no secret-derived values in logs."""
import json
import logging
from pathlib import Path

import pytest

from app.api.routes.webhooks import _verify_keycloak_signature

VECTORS = json.loads(
    (Path(__file__).resolve().parents[3] / "cloudflare" / "packages" / "shared"
     / "test-vectors" / "webhook_signatures.json").read_text()
)["keycloak"]


@pytest.mark.parametrize("case", VECTORS["cases"])
def test_signature_vectors(case):
    assert _verify_keycloak_signature(
        case["body"].encode(), case["signature"], VECTORS["secret"]
    ) is case["valid"]


def test_signature_values_never_logged(caplog):
    """Regression: the verifier used to log received/expected signature prefixes at INFO."""
    good = VECTORS["cases"][0]
    with caplog.at_level(logging.DEBUG, logger="app.api.routes.webhooks"):
        _verify_keycloak_signature(good["body"].encode(), good["signature"], VECTORS["secret"])
        _verify_keycloak_signature(good["body"].encode(), "0" * 64, VECTORS["secret"])

    text = caplog.text
    assert good["signature"][:16] not in text
    assert "expected_hex" not in text
    assert all(r.levelno < logging.INFO for r in caplog.records if "mismatch" in r.getMessage())


async def test_handle_keycloak_event_rejects_non_object(db_session):
    from app.api.routes.webhooks import handle_keycloak_event

    with pytest.raises(ValueError):
        await handle_keycloak_event(["not", "an", "object"], db_session)


async def test_handle_keycloak_login_audits_known_user(db_session):
    from sqlalchemy import select

    from app.api.routes.webhooks import handle_keycloak_event
    from app.models.audit_log import AuditLog
    from app.models.user import User, UserRole

    user = User(email="kc@example.com", first_name="K", last_name="C", country="USA",
                role=UserRole.INVITEE.value, pandas_username="kcuser")
    db_session.add(user)
    await db_session.commit()

    result = await handle_keycloak_event(
        {"type": "access.LOGIN", "authDetails": {"username": "kcuser", "clientId": "web"}}, db_session
    )
    assert result == {"status": "ok", "event": "access.LOGIN"}
    logs = (await db_session.execute(
        select(AuditLog).where(AuditLog.action == "KEYCLOAK_LOGIN", AuditLog.user_id == user.id)
    )).scalars().all()
    assert len(logs) == 1
