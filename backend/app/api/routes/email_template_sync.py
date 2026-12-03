"""Email template sync from the event-email-templates repo (CI).

PUT /api/email-templates/sync/{name} creates or updates one template, rendered by
the portal with sandboxed Jinja. Called by a GitHub Action on every push, with a
service API key that has the "email_templates.write" scope. Only keys issued in
the admin UI work here: the legacy BOT_API_KEY env fallback (which has every
scope) is refused, so the Discord bot's key can't change email templates.
"""
import hashlib
import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Path, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_db
from app.models.email_template import EmailTemplate
from app.models.service_api_key import ServiceAPIKey

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/email-templates", tags=["Email template sync"])

SYNC_SCOPE = "email_templates.write"
NAME_PATTERN = r"^[a-z0-9_]{1,100}$"


async def require_template_sync_key(
    authorization: str = Header(...),
    db: AsyncSession = Depends(get_db),
) -> ServiceAPIKey:
    """A database-issued service key with the template-sync scope (no env fallback)."""
    token = authorization[7:].strip() if authorization.startswith("Bearer ") else ""
    if not token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Bearer token required")
    key = (await db.execute(
        select(ServiceAPIKey).where(
            ServiceAPIKey.key_hash == hashlib.sha256(token.encode()).hexdigest(),
            ServiceAPIKey.is_active == True,  # noqa: E712
        )
    )).scalar_one_or_none()
    if key is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")
    expires_at = key.expires_at
    if expires_at is not None and expires_at.tzinfo is None:   # SQLite returns naive datetimes
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at is not None and expires_at < datetime.now(timezone.utc):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="API key has expired")
    if SYNC_SCOPE not in (key.scopes or []):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=f"API key does not have '{SYNC_SCOPE}' scope")
    key.last_used_at = datetime.now(timezone.utc)
    return key


class TemplateSync(BaseModel):
    html_content: str = Field(..., min_length=1, max_length=500_000)
    subject: Optional[str] = Field(None, max_length=500, description="Required when creating; kept if omitted on update")
    display_name: Optional[str] = Field(None, max_length=255)
    description: Optional[str] = None
    text_content: Optional[str] = Field(None, max_length=200_000)
    source_commit: str = Field(..., min_length=7, max_length=64, pattern=r"^[0-9a-f]+$")


def _sample_variables() -> dict:
    """Plausible values so validation renders every branch that depends on them."""
    sample = {k: "x" for k in (
        "first_name", "last_name", "email", "username", "role", "role_display", "role_name",
        "role_label", "role_upper", "a_or_an", "pandas_username", "pandas_password", "password",
        "password_phonetic", "confirm_url", "confirmation_url", "login_url", "survey_url",
        "support_email", "privacy_policy_url", "event_name", "event_date_range", "event_time",
        "venue_name", "venue_address", "venue_room", "logo_url", "org_address", "contact_url",
        "reset_url", "decline_url", "map_url", "map_gate_url", "sponsor_name",
    )}
    sample["responsibilities"] = ["x", "y"]
    return sample


@router.put("/sync/{name}")
async def sync_template(
    data: TemplateSync,
    name: str = Path(..., pattern=NAME_PATTERN),
    api_key: ServiceAPIKey = Depends(require_template_sync_key),
    db: AsyncSession = Depends(get_db),
):
    """Create or update a template from the repo. Rejected (422) if it doesn't render."""
    from app.services import email_jinja
    from app.services.audit_service import AuditService

    problems = email_jinja.validate(data.subject or "", data.html_content, data.text_content, _sample_variables())
    if problems:
        raise HTTPException(status_code=422, detail={"message": "Template doesn't render", "problems": problems})

    template = (await db.execute(select(EmailTemplate).where(EmailTemplate.name == name))).scalar_one_or_none()
    created = template is None
    if created:
        if not data.subject:
            raise HTTPException(status_code=422, detail="subject is required to create a template")
        template = EmailTemplate(
            name=name,
            display_name=data.display_name or name.replace("_", " ").title(),
            subject=data.subject,
            html_content=data.html_content,
            is_active=True,
        )
        db.add(template)

    desired = {
        "html_content": data.html_content,
        "text_content": data.text_content,
        "engine": "jinja",
        "sendgrid_template_id": None,   # the portal renders it from now on
    }
    for field in ("subject", "display_name", "description"):
        if getattr(data, field) is not None:
            desired[field] = getattr(data, field)
    changed = sorted(k for k, v in desired.items() if getattr(template, k) != v) if not created else sorted(desired)
    for k, v in desired.items():
        setattr(template, k, v)
    template.source_commit = data.source_commit
    template.synced_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(template)

    if created or changed:
        await AuditService(db).log(
            action="EMAIL_TEMPLATE_SYNCED",
            resource_type="EMAIL_TEMPLATE",
            resource_id=template.id,
            details={"name": name, "created": created, "changed": changed,
                     "source_commit": data.source_commit, "client": api_key.name},
        )
    logger.info("Template %s synced from %s (%s)", name, data.source_commit[:12],
                "created" if created else ("changed: " + ", ".join(changed) if changed else "unchanged"))
    return {"name": name, "id": template.id, "created": created, "changed": changed,
            "source_commit": data.source_commit}
