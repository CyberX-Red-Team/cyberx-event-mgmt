"""Frontend view routes for serving HTML templates."""
import logging
from datetime import datetime
from pathlib import Path
from fastapi import APIRouter, Depends, Request, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from sqlalchemy import select

logger = logging.getLogger(__name__)

from app.api.exceptions import forbidden
from app.dependencies import get_optional_user, get_current_active_user, get_current_sponsor_user, get_db, require_permission
from app.api.utils.dependencies import get_event_service
from app.models.user import User
from app.models.event import EventParticipation
from app.services.event_service import EventService
from app.config import get_version, get_settings
from sqlalchemy.ext.asyncio import AsyncSession


router = APIRouter(tags=["Views"])

# Configure Jinja2 templates - path is relative to backend directory
templates_path = Path(__file__).parent.parent.parent.parent.parent / "frontend" / "templates"
templates = Jinja2Templates(directory=str(templates_path))

# Add global context processors
templates.env.globals["app_version"] = get_version()
_settings = get_settings()
templates.env.globals["app_environment"] = _settings.ENVIRONMENT
from app.services.email_delivery import email_sandbox_enabled  # noqa: E402
templates.env.globals["sendgrid_sandbox_mode"] = email_sandbox_enabled(_settings)
templates.env.globals["url_prefix"] = "/admin"
from app.utils.provisioning import is_sponsor  # noqa: E402
templates.env.globals["is_sponsor"] = is_sponsor


# Authentication pages
@router.get("/login", response_class=HTMLResponse)
async def login_page(
    request: Request,
    current_user: User = Depends(get_optional_user)
):
    """Render login page."""
    # Redirect if already logged in
    if current_user:
        if current_user.is_admin or current_user.role == 'admin':
            return RedirectResponse(url="/admin/dashboard", status_code=302)
        return RedirectResponse(url="/portal", status_code=302)

    return templates.TemplateResponse(
        request,
        "pages/auth/login.html",
        {"request": request, "now": datetime.now()}
    )


@router.get("/forgot-password", response_class=HTMLResponse)
async def forgot_password_page(
    request: Request,
    current_user: User = Depends(get_optional_user)
):
    """Render forgot password page."""
    if current_user:
        if current_user.is_admin or current_user.role == 'admin':
            return RedirectResponse(url="/admin/dashboard", status_code=302)
        return RedirectResponse(url="/portal", status_code=302)

    return templates.TemplateResponse(
        request,
        "pages/auth/forgot_password.html",
        {"request": request, "now": datetime.now()}
    )


@router.get("/reset-password", response_class=HTMLResponse)
async def reset_password_page(
    request: Request,
    current_user: User = Depends(get_optional_user)
):
    """Render reset password page."""
    if current_user:
        if current_user.is_admin or current_user.role == 'admin':
            return RedirectResponse(url="/admin/dashboard", status_code=302)
        return RedirectResponse(url="/portal", status_code=302)

    return templates.TemplateResponse(
        request,
        "pages/auth/reset_password.html",
        {"request": request, "now": datetime.now()}
    )


@router.get("/confirm", response_class=HTMLResponse)
async def confirmation_page(
    request: Request
):
    """Render public confirmation page (no authentication required)."""
    return templates.TemplateResponse(
        request,
        "pages/public/confirm.html",
        {"request": request, "now": datetime.now()}
    )


@router.get("/future-contact/withdraw", response_class=HTMLResponse)
async def withdraw_future_contact_page(
    request: Request,
    token: str = "",
    db: AsyncSession = Depends(get_db),
):
    """
    Link in announcements and future-event invitations. Opening it only shows a
    confirmation with one button: email scanners and link previews fetch links
    but don't submit forms, so they can't withdraw anyone's consent.
    """
    from app.services.consent_service import read_withdraw_token

    user_id = read_withdraw_token(token) if token else None
    user = await db.get(User, user_id) if user_id else None
    if user is None:
        state = "invalid"
    elif user.future_contact_consent is False:
        state = "already"
    else:
        state = "confirm"
    return _withdraw_page(request, state, token)


@router.post("/future-contact/withdraw", response_class=HTMLResponse)
async def withdraw_future_contact(
    request: Request,
    token: str = "",
    db: AsyncSession = Depends(get_db),
):
    """
    Withdraw future-contact consent. Reached from the confirmation button, or
    directly by a mail client's one-click unsubscribe (RFC 8058 List-Unsubscribe-Post,
    body "List-Unsubscribe=One-Click", token in the URL). CSRF-exempt: the signed
    token authorizes it, and it can only turn optional emails off.
    """
    from datetime import timezone
    from app.services.consent_service import read_withdraw_token, set_future_contact_consent
    from app.services.audit_service import AuditService

    if not token:
        form = await request.form()
        token = str(form.get("token") or "")
    user_id = read_withdraw_token(token) if token else None
    user = await db.get(User, user_id) if user_id else None
    if user is None:
        return _withdraw_page(request, "invalid", "")
    if user.future_contact_consent is not False:
        set_future_contact_consent(user, False, datetime.now(timezone.utc))
        await db.commit()
        await AuditService(db).log(
            user_id=user.id,
            action="PRIVACY_CHOICES_RECORDED",
            resource_type="USER",
            resource_id=user.id,
            details={"source": "withdraw_link", "future_contact_consent": False},
        )
    return _withdraw_page(request, "done", "")


@router.get("/surveys/opt-out", response_class=HTMLResponse)
async def survey_opt_out_page(
    request: Request,
    token: str = "",
    db: AsyncSession = Depends(get_db),
):
    """
    Link in every survey email. Opening it only shows a confirmation with one
    button (email scanners and link previews fetch links but don't submit forms).
    """
    from app.services.consent_service import read_survey_opt_out_token

    user_id = read_survey_opt_out_token(token) if token else None
    user = await db.get(User, user_id) if user_id else None
    if user is None:
        state = "invalid"
    elif user.survey_opt_out:
        state = "already"
    else:
        state = "confirm"
    return _survey_page(request, state, token)


@router.post("/surveys/opt-out", response_class=HTMLResponse)
async def survey_opt_out(
    request: Request,
    token: str = "",
    db: AsyncSession = Depends(get_db),
):
    """
    Opt out of survey emails. Reached from the confirmation button, or directly by
    a mail client's one-click unsubscribe (RFC 8058, token in the URL).
    CSRF-exempt: the signed token authorizes it, and it can only turn surveys off.
    """
    from datetime import timezone
    from app.services.consent_service import read_survey_opt_out_token, set_survey_opt_out
    from app.services.audit_service import AuditService

    if not token:
        form = await request.form()
        token = str(form.get("token") or "")
    user_id = read_survey_opt_out_token(token) if token else None
    user = await db.get(User, user_id) if user_id else None
    if user is None:
        return _survey_page(request, "invalid", "")
    if not user.survey_opt_out:
        set_survey_opt_out(user, True, datetime.now(timezone.utc))
        await db.commit()
        await AuditService(db).log(
            user_id=user.id,
            action="PRIVACY_CHOICES_RECORDED",
            resource_type="USER",
            resource_id=user.id,
            details={"source": "survey_link", "survey_opt_out": True},
        )
    return _survey_page(request, "done", "")


def _survey_page(request: Request, state: str, token: str):
    return templates.TemplateResponse(
        request,
        "pages/public/survey_opt_out.html",
        {"request": request, "state": state, "token": token,
         "privacy_url": _settings.PRIVACY_POLICY_URL,
         "contact_email": _settings.PRIVACY_CONTACT_EMAIL},
        status_code=400 if state == "invalid" else 200,
    )


def _withdraw_page(request: Request, state: str, token: str):
    return templates.TemplateResponse(
        request,
        "pages/public/future_contact_withdrawn.html",
        {"request": request, "state": state, "token": token,
         "privacy_url": _settings.PRIVACY_POLICY_URL,
         "contact_email": _settings.PRIVACY_CONTACT_EMAIL},
        status_code=400 if state == "invalid" else 200,
    )


@router.get("/", response_class=HTMLResponse)
async def home_page(
    request: Request,
    current_user: User = Depends(get_optional_user)
):
    """Home page - redirect to appropriate dashboard."""
    if not current_user:
        return RedirectResponse(url="/login", status_code=302)

    if current_user.is_admin or current_user.role == 'admin':
        return RedirectResponse(url="/admin/dashboard", status_code=302)

    return RedirectResponse(url="/portal", status_code=302)


# Admin pages
@router.get("/admin/dashboard", response_class=HTMLResponse)
async def admin_dashboard_page(
    request: Request,
    current_user: User = Depends(get_current_active_user)
):
    """Render admin dashboard."""
    return templates.TemplateResponse(
        request,
        "pages/admin/dashboard.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "dashboard",
            "now": datetime.now()
        }
    )


@router.get("/admin/participants")
async def admin_participants_page(
    current_user: User = Depends(require_permission("participants.view_all"))
):
    """Redirect to unified invitees page."""
    return RedirectResponse(url="/admin/users", status_code=301)


@router.get("/admin/participants/add")
async def admin_add_participant_page(
    current_user: User = Depends(require_permission("participants.view_all"))
):
    """Redirect to unified invitees page."""
    return RedirectResponse(url="/admin/users", status_code=301)


@router.get("/admin/participants/{participant_id}")
async def admin_edit_participant_page(
    participant_id: int,
    current_user: User = Depends(require_permission("participants.view_all"))
):
    """Redirect to unified invitees page."""
    return RedirectResponse(url="/admin/users", status_code=301)


@router.get("/admin/vpn", response_class=HTMLResponse)
async def admin_vpn_page(
    request: Request,
    current_user: User = Depends(require_permission("vpn.manage_pool"))
):
    """Render VPN management page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/vpn.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "vpn",
            "now": datetime.now()
        }
    )


@router.get("/admin/cpe-certificates", response_class=HTMLResponse)
async def admin_cpe_certificates_page(
    request: Request,
    current_user: User = Depends(require_permission("cpe.manage"))
):
    """Render CPE certificate management page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/cpe_certificates.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "cpe-certificates",
            "now": datetime.now()
        }
    )


@router.get("/admin/email", response_class=HTMLResponse)
async def admin_email_page(
    request: Request,
    current_user: User = Depends(require_permission("email.view"))
):
    """Render email management page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/email.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "email",
            "now": datetime.now()
        }
    )


@router.get("/admin/users", response_class=HTMLResponse)
async def admin_users_page(
    request: Request,
    current_user: User = Depends(require_permission("participants.view_all"))
):
    """Render user management page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/users.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "participants",
            "now": datetime.now()
        }
    )


@router.get("/admin/audit", response_class=HTMLResponse)
async def admin_audit_page(
    request: Request,
    current_user: User = Depends(require_permission("admin.view_audit_log"))
):
    """Render audit log page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/audit.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "audit",
            "now": datetime.now()
        }
    )


@router.get("/admin/workflows", response_class=HTMLResponse)
async def admin_workflows_page(
    request: Request,
    current_user: User = Depends(require_permission("email.manage_workflows"))
):
    """Render email workflows management page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/workflows.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "workflows",
            "now": datetime.now()
        }
    )


@router.get("/admin/events", response_class=HTMLResponse)
async def admin_events_page(
    request: Request,
    current_user: User = Depends(require_permission("events.view"))
):
    """Render events management page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/events.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "events",
            "now": datetime.now()
        }
    )


@router.get("/admin/instances", response_class=HTMLResponse)
async def admin_instances_page(
    request: Request,
    current_user: User = Depends(require_permission("instances.view_all"))
):
    """Render instance management page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/instances.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "instances",
            "now": datetime.now()
        }
    )


@router.get("/admin/instance-templates", response_class=HTMLResponse)
async def admin_instance_templates_page(
    request: Request,
    current_user: User = Depends(require_permission("cloud.manage_templates"))
):
    """Render instance templates management page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/instance_templates.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "instance-templates",
            "now": datetime.now()
        }
    )


@router.get("/admin/discord-roles", response_class=HTMLResponse)
async def admin_discord_roles_page(
    request: Request,
    current_user: User = Depends(require_permission("discord.manage"))
):
    """Render the Discord role labels page (#52)."""
    return templates.TemplateResponse(
        request,
        "pages/admin/discord_roles.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "discord_roles",
            "now": datetime.now()
        }
    )


@router.get("/admin/roles", response_class=HTMLResponse)
async def admin_roles_page(
    request: Request,
    current_user: User = Depends(require_permission("admin.manage_roles"))
):
    """Render roles & permissions management page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/roles.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "roles",
            "now": datetime.now()
        }
    )


@router.get("/admin/settings", response_class=HTMLResponse)
async def admin_settings_page(
    request: Request,
    current_user: User = Depends(require_permission("admin.manage_settings"))
):
    """Render system settings page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/settings.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "settings",
            "now": datetime.now()
        }
    )


@router.get("/admin/cloud-init", response_class=HTMLResponse)
async def admin_cloud_init_page(
    request: Request,
    current_user: User = Depends(require_permission("cloud.manage_images"))
):
    """Render cloud-init template management page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/cloud_init.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "cloud_init",
            "now": datetime.now()
        }
    )


@router.get("/admin/licenses", response_class=HTMLResponse)
async def admin_licenses_page(
    request: Request,
    current_user: User = Depends(require_permission("licenses.view"))
):
    """Render license products management page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/license_products.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "licenses",
            "now": datetime.now()
        }
    )


@router.get("/admin/tls-certificates", response_class=HTMLResponse)
async def admin_tls_certificates_page(
    request: Request,
    current_user: User = Depends(require_permission("tls.manage"))
):
    """Render TLS certificate management page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/tls_certificates.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "tls-certificates",
            "now": datetime.now()
        }
    )


@router.get("/admin/action-responses", response_class=HTMLResponse)
async def admin_action_responses_page(
    request: Request,
    current_user: User = Depends(require_permission("actions.view"))
):
    """Render action responses page."""
    return templates.TemplateResponse(
        request,
        "pages/admin/action_responses.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "action-responses",
            "now": datetime.now()
        }
    )


# Sponsor pages
@router.get("/sponsor/invitees", response_class=HTMLResponse)
async def sponsor_invitees_page(
    request: Request,
    current_user: User = Depends(get_current_sponsor_user)
):
    """Render sponsor invitees management page."""
    return templates.TemplateResponse(
        request,
        "pages/sponsor/invitees.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "invitees",
            "now": datetime.now()
        }
    )


@router.get("/profile", response_class=HTMLResponse)
async def profile_page(
    request: Request,
    current_user: User = Depends(get_current_active_user)
):
    """Render user profile/settings page."""
    return templates.TemplateResponse(
        request,
        "pages/profile.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "profile",
            "now": datetime.now()
        }
    )


# Participant portal pages
@router.get("/portal", response_class=HTMLResponse)
async def participant_portal_page(
    request: Request,
    current_user: User = Depends(get_current_active_user)
):
    """Render participant portal dashboard."""
    return templates.TemplateResponse(
        request,
        "pages/participant/portal.html",
        {
            "request": request,
            "current_user": current_user,
            "now": datetime.now()
        }
    )


@router.get("/portal/minors", response_class=HTMLResponse)
async def guardian_minors_page(
    request: Request,
    current_user: User = Depends(get_current_active_user)
):
    """Parent/guardian page for linked participants under 18 (data via /api/guardian,
    which checks the relationship; the page itself shows nothing without a link)."""
    return templates.TemplateResponse(
        request,
        "pages/participant/minors.html",
        {"request": request, "current_user": current_user, "active_page": "minors",
         "now": datetime.now()}
    )


@router.get("/admin/minors", response_class=HTMLResponse)
async def admin_minors_page(
    request: Request,
    current_user: User = Depends(require_permission("participants.view_all"))
):
    """Render admin view of participants under 18."""
    return templates.TemplateResponse(
        request,
        "pages/admin/minors.html",
        {"request": request, "current_user": current_user, "active_page": "minors",
         "now": datetime.now()}
    )


@router.get("/portal/ssh-key", response_class=HTMLResponse)
async def participant_ssh_key_page(
    request: Request,
    current_user: User = Depends(get_current_active_user),
    event_service: EventService = Depends(get_event_service),
    db: AsyncSession = Depends(get_db)
):
    """Render participant SSH key page."""

    # Get the active event
    active_event = await event_service.get_active_event()
    if not active_event:
        raise HTTPException(status_code=404, detail="No active event found")

    # Check if user is a confirmed participant (admins and sponsors bypass this check)
    if current_user.role != "admin" and current_user.role != "sponsor":
        result = await db.execute(
            select(EventParticipation).where(
                EventParticipation.user_id == current_user.id,
                EventParticipation.event_id == active_event.id
            )
        )
        participation = result.scalar_one_or_none()

        if not participation:
            logger.warning(
                "No participation record found for user %s (id=%d, role=%s) in event %s (id=%d)",
                current_user.email, current_user.id, current_user.role,
                active_event.name, active_event.id
            )
            raise forbidden("You must be a confirmed participant to access the SSH key")

        if participation.status != "confirmed":
            logger.warning(
                "User %s has participation status '%s' (not 'confirmed') for event %s",
                current_user.email, participation.status, active_event.name
            )
            raise forbidden("You must be a confirmed participant to access the SSH key")

    return templates.TemplateResponse(
        request,
        "pages/participant/ssh_key.html",
        {
            "request": request,
            "current_user": current_user,
            "event_id": active_event.id,
            "event_name": active_event.name,
            "event_slug": active_event.slug,
            "now": datetime.now()
        }
    )
