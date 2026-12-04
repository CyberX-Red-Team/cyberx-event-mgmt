"""Webhook handlers for external services."""
import json
import logging
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, status, Request, Header
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_db
from app.config import get_settings
from app.services.email_event_ingest import ingest_sendgrid_events
from app.utils.webhook_security import (
    verify_sendgrid_signature,
    verify_timestamp_freshness
)

logger = logging.getLogger(__name__)


settings = get_settings()
router = APIRouter(prefix="/api/webhooks", tags=["Webhooks"])


@router.post("/sendgrid")
async def sendgrid_webhook(
    request: Request,
    x_twilio_email_event_webhook_signature: Optional[str] = Header(
        None,
        alias="X-Twilio-Email-Event-Webhook-Signature"
    ),
    x_twilio_email_event_webhook_timestamp: Optional[str] = Header(
        None,
        alias="X-Twilio-Email-Event-Webhook-Timestamp"
    ),
    db: AsyncSession = Depends(get_db),
):
    """
    Handle SendGrid event webhooks with signature verification.

    SendGrid sends events for:
    - processed: Email accepted for delivery
    - delivered: Email delivered to recipient
    - open: Recipient opened email
    - click: Recipient clicked a link
    - bounce: Email bounced
    - dropped: Email dropped (invalid, blocked, etc.)
    - spamreport: Recipient marked as spam
    - unsubscribe: Recipient unsubscribed
    - deferred: Email delivery deferred

    Security:
    - Verifies the ECDSA (P-256 / SHA-256) signature when
      SENDGRID_WEBHOOK_VERIFICATION_KEY is configured
    - Checks timestamp to prevent replay attacks

    Reliability:
    - The whole batch is stored in one transaction (see
      app.services.email_event_ingest); duplicates are ignored.
    - Returns 5xx on processing errors so SendGrid retries.
    """
    # Get raw body for signature verification
    raw_body = await request.body()

    # Verify signature if verification key is configured
    if settings.SENDGRID_WEBHOOK_VERIFICATION_KEY:
        # Check signature
        if not verify_sendgrid_signature(
            payload=raw_body,
            signature=x_twilio_email_event_webhook_signature or "",
            timestamp=x_twilio_email_event_webhook_timestamp or "",
            verification_key=settings.SENDGRID_WEBHOOK_VERIFICATION_KEY
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid webhook signature"
            )

        # Check timestamp freshness (prevents replay attacks)
        if not verify_timestamp_freshness(
            x_twilio_email_event_webhook_timestamp or "",
            max_age_seconds=600  # 10 minutes
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Webhook timestamp is too old or invalid"
            )

    # Parse the batch. Malformed JSON is a client error (retrying won't help).
    try:
        events = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON body")
    if not isinstance(events, list):
        events = [events]

    # Staging and production share one SendGrid account, so this webhook also
    # receives the other environment's events. Drop events tagged for another
    # environment (untagged ones predate tagging and are kept).
    from app.services.email_service import SENDGRID_ENV_ARG
    here = settings.ENVIRONMENT or "development"
    before = len(events)
    events = [e for e in events if not (isinstance(e, dict) and e.get(SENDGRID_ENV_ARG) not in (None, here))]
    if len(events) != before:
        logger.info("SendGrid webhook: dropped %d event(s) tagged for another environment", before - len(events))

    # One transaction for the whole batch. On failure, return 5xx so SendGrid
    # retries the delivery; ON CONFLICT (sendgrid_event_id) DO NOTHING makes
    # the retry safe. (The old handler returned 200 on errors, so failed
    # events were silently lost.)
    try:
        result = await ingest_sendgrid_events(db, events)
    except Exception:
        logger.exception("SendGrid webhook batch failed (%d events); returning 500 for retry", len(events))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Processing error; please retry",
        )

    if result.skipped:
        logger.warning("SendGrid webhook: skipped %d malformed event(s)", result.skipped)
    logger.info("SendGrid webhook batch: %s", result.as_dict())
    return {
        "status": "ok",
        "processed": result.inserted + result.duplicates,
        "total": result.received,
        **result.as_dict(),
    }


@router.post("/sendgrid/inbound")
async def sendgrid_inbound_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """
    Handle SendGrid inbound parse webhook for email replies.

    This can be used to process participant replies to automated emails.
    """
    try:
        # Parse form data (SendGrid sends inbound as multipart/form-data)
        form = await request.form()

        from_email = form.get("from")
        subject = form.get("subject")

        # Log inbound email for processing
        # TODO: Implement inbound email processing logic (to/text/html fields)

        return {"status": "ok", "from": from_email, "subject": subject}

    except Exception as e:
        print(f"SendGrid inbound webhook error: {e}")
        return {"status": "error", "message": str(e)}


@router.post("/discord")
async def discord_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """
    Handle Discord webhook events.

    This can be used for:
    - New member joined server
    - Member left server
    - Role assignments
    """
    try:
        data = await request.json()

        event_type = data.get("t")  # Event type; event data is data["d"]

        if event_type == "GUILD_MEMBER_ADD":
            # New member joined
            # TODO: Update user record with Discord info (data["d"]["user"])
            pass

        elif event_type == "GUILD_MEMBER_REMOVE":
            # Member left
            # TODO: Update user record (data["d"]["user"]["id"])
            pass

        return {"status": "ok", "event": event_type}

    except Exception as e:
        print(f"Discord webhook error: {e}")
        return {"status": "error", "message": str(e)}


@router.post("/keycloak")
async def keycloak_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    """
    Handle Keycloak event webhooks from the p2-inc/keycloak-events plugin.

    EventRepresentation payload fields:
    - uid: Unique event ID
    - time: Event timestamp (epoch ms)
    - realmId, realmName: Realm identifiers
    - type: Prefixed event type (e.g. "access.LOGIN", "access.REGISTER")
    - operationType: For admin events (CREATE, UPDATE, DELETE, ACTION)
    - resourcePath, resourceType: For admin events
    - authDetails: {realmId, clientId, userId, ipAddress, username, sessionId}
    - details: Key-value map with additional event context
    - error: Error string if the event represents a failure

    Security:
    - Verifies HMAC-SHA256 signature if KEYCLOAK_WEBHOOK_SECRET is configured
    - Logs events to audit trail
    """
    # Verify webhook signature if secret is configured
    if settings.KEYCLOAK_WEBHOOK_SECRET:
        raw_body = await request.body()
        signature = request.headers.get("X-Keycloak-Signature", "")

        if not _verify_keycloak_signature(
            raw_body, signature, settings.KEYCLOAK_WEBHOOK_SECRET
        ):
            logger.warning(
                f"Keycloak webhook signature verification failed. "
                f"Header present: {bool(signature)}, "
                f"IP: {request.client.host if request.client else 'unknown'}"
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid webhook signature"
            )

    try:
        data = await request.json()
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON body")

    try:
        return await handle_keycloak_event(data, db)
    except Exception as e:
        logger.error(f"Keycloak webhook error: {e}", exc_info=True)
        return {"status": "error", "message": "Internal processing error"}


async def handle_keycloak_event(data: dict, db: AsyncSession) -> dict:
    """Process one verified Keycloak event (audit + PowerDNS side effects).

    Shared by the public webhook above and the internal endpoint the
    Cloudflare queue consumer calls (app.api.routes.internal). Raises on
    unexpected errors so the internal caller can return 5xx and be retried.
    """
    if not isinstance(data, dict):
        raise ValueError("Keycloak event must be a JSON object")
    if settings.KEYCLOAK_WEBHOOK_DEBUG:
        logger.info(f"Keycloak webhook raw payload: {json.dumps(data, indent=2, default=str)}")

    # p2-inc/keycloak-events uses prefixed type (e.g. "access.LOGIN")
    raw_type = data.get("type") or ""
    # Strip the prefix (access., admin., etc.) to get the base event type
    event_type = raw_type.rsplit(".", 1)[-1].upper() if raw_type else ""

    # authDetails contains user context (username, IP, etc.)
    auth_details = data.get("authDetails") or {}
    username = auth_details.get("username", "")
    ip_address = auth_details.get("ipAddress")
    client_id = auth_details.get("clientId")
    session_id = auth_details.get("sessionId")

    # (data["details"] carries extra context; not used yet)

    realm = data.get("realmId", "")
    realm_name = data.get("realmName", "")
    error = data.get("error")

    logger.info(
        f"Keycloak webhook: type={raw_type}, username={username}, "
        f"realm={realm_name or realm}"
    )

    if error:
        logger.warning(
            f"Keycloak event error: type={raw_type}, username={username}, "
            f"error={error}"
        )

    if event_type == "LOGIN":
        # User authenticated in the exercise environment
        if username:
            from sqlalchemy import select as sa_select
            from app.models.user import User
            from app.services.audit_service import AuditService
            result = await db.execute(
                sa_select(User).where(User.pandas_username == username)
            )
            user = result.scalar_one_or_none()
            if user:
                audit = AuditService(db)
                await audit.log(
                    action="KEYCLOAK_LOGIN",
                    user_id=user.id,
                    ip_address=ip_address,
                    details={
                        "username": username,
                        "realm": realm_name or realm,
                        "client_id": client_id,
                        "session_id": session_id,
                    }
                )

            # PowerDNS-Admin: auto-assign user to configured account
            if client_id == "powerdns-admin":
                if settings.POWERDNS_API_URL and settings.POWERDNS_USERNAME:
                    try:
                        from app.services.powerdns_service import PowerDNSService
                        pdns = PowerDNSService()
                        pdns_result = await pdns.ensure_user_in_account(
                            username, settings.POWERDNS_ACCOUNT_NAME
                        )
                        logger.info(
                            f"PowerDNS account assignment: username={username}, "
                            f"result={pdns_result['status']}"
                        )
                    except Exception as e:
                        logger.warning(
                            f"PowerDNS account assignment failed for "
                            f"{username}: {e}"
                        )

    elif event_type == "LOGIN_ERROR":
        logger.warning(
            f"Keycloak login failure: username={username}, "
            f"ip={ip_address}, error={error}"
        )

    elif event_type == "REGISTER":
        # Self-registration in Keycloak (unexpected — users are pre-provisioned)
        logger.warning(
            f"Unexpected Keycloak self-registration: username={username}"
        )

    elif event_type in ("UPDATE_PASSWORD", "RESET_PASSWORD"):
        # Password changed directly in Keycloak
        logger.info(
            f"Password changed in Keycloak for username={username}"
        )

    elif event_type == "LOGOUT":
        logger.info(
            f"Keycloak logout: username={username}, session={session_id}"
        )

    # Admin events come via operationType + resourceType/resourcePath
    operation_type = data.get("operationType")
    if operation_type:
        resource_type = data.get("resourceType", "unknown")
        resource_path = data.get("resourcePath", "")
        logger.info(
            f"Keycloak admin event: {operation_type} "
            f"resource={resource_type} path={resource_path}"
        )

    return {"status": "ok", "event": raw_type}


def _verify_keycloak_signature(payload: bytes, signature: str, secret: str) -> bool:
    """Verify Keycloak webhook HMAC-SHA256 signature.

    The p2-inc/keycloak-events plugin sends HMAC-SHA256 as hex.
    We compare in both hex and Base64 to be robust.
    """
    if not signature:
        logger.warning("Keycloak webhook missing signature header")
        return False

    import base64
    import hmac
    import hashlib

    # Strip optional "sha256=" prefix (some webhook implementations add it)
    sig_value = signature
    if sig_value.startswith("sha256="):
        sig_value = sig_value[7:]

    computed = hmac.new(
        secret.encode('utf-8'),
        payload,
        hashlib.sha256
    ).digest()

    expected_hex = computed.hex()
    expected_b64 = base64.b64encode(computed).decode('utf-8')

    # Compare as hex (p2-inc/keycloak-events default format)
    if hmac.compare_digest(expected_hex, sig_value):
        return True

    # Fallback: compare as Base64
    if hmac.compare_digest(expected_b64, sig_value):
        return True

    # Lengths only: never log the received or expected signature values.
    logger.debug(
        "Keycloak signature mismatch (received_len=%d, payload_len=%d)",
        len(sig_value), len(payload),
    )
    return False


@router.get("/health")
async def webhook_health():
    """Health check for webhook endpoints."""
    return {"status": "healthy", "webhooks": ["sendgrid", "discord", "keycloak"]}
