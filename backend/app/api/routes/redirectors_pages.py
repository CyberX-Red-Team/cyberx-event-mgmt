"""HTML page routes for the Redirector Manager UI.

These routes serve Jinja2 templates. They are separate from the REST API
routes in redirectors.py and should be included alongside views.py in main.py.

Integration in main.py:
    from app.api.routes import redirectors as redirectors_api
    from app.api.routes import redirectors_pages
    app.include_router(redirectors_api.router)
    app.include_router(redirectors_pages.router)
"""
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from app.dependencies import get_db, require_permission
from app.models.instance import Instance
from app.models.redirector import Redirector
from app.models.user import User
from app.services.redirector_service import RedirectorService
from app.api.routes.views import templates
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(tags=["Redirector Pages"])


async def _can_view_redirector(
    user: User, redirector: Redirector, db: AsyncSession
) -> bool:
    """Return True when the user may view the given redirector detail page.

    Mirrors the API-side rule: admins always; owners always; sponsors for
    any row owned by one of their invitees; anyone else only when the row
    is marked public.
    """
    if user.has_permission("redirectors.view_all"):
        return True
    if redirector.owner_id == user.id:
        return True
    if redirector.visibility == "public":
        return True
    if getattr(user, "is_sponsor_role", False) and redirector.owner_id:
        owner = await db.get(User, redirector.owner_id)
        if owner is not None and owner.sponsor_id == user.id:
            return True
    return False


async def _reboot_rights(
    user: User, redirector: Redirector, linked: Instance | None, db: AsyncSession
) -> tuple[bool, bool]:
    """(can_reboot, can_power_cycle) for the Reboot button (#36). Mirrors
    POST /api/redirectors/{id}/reboot: a live linked instance, redirectors.manage,
    and owner / owner's sponsor / admin (public visibility doesn't count).
    Power-cycle is admin-only."""
    from app.utils.provisioning import is_admin
    if linked is None or linked.status == "DELETED" or not linked.provider_instance_id:
        return False, False
    if not user.has_permission("redirectors.manage"):
        return False, False
    allowed = user.has_permission("redirectors.view_all") or redirector.owner_id == user.id
    if not allowed and getattr(user, "is_sponsor_role", False) and redirector.owner_id:
        owner = await db.get(User, redirector.owner_id)
        allowed = owner is not None and owner.sponsor_id == user.id
    return allowed, allowed and is_admin(user)


@router.get("/admin/redirectors", response_class=HTMLResponse)
async def redirectors_list_page(
    request: Request,
    current_user: User = Depends(require_permission("redirectors.view")),
):
    """Render the redirectors list page."""
    return templates.TemplateResponse(
        request,
        "pages/redirectors/list.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "redirectors",
            "now": datetime.now(),
        },
    )


@router.get("/admin/redirectors/{redirector_id}", response_class=HTMLResponse)
async def redirector_detail_page(
    redirector_id: str,
    request: Request,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """Render the redirector detail page with stream configs."""
    svc = RedirectorService(db)
    redirector = await svc.get_redirector(redirector_id)
    if not redirector:
        raise HTTPException(status_code=404, detail="Redirector not found.")
    if not await _can_view_redirector(current_user, redirector, db):
        raise HTTPException(status_code=403, detail="Not authorized to access this redirector.")

    instance_visibility = None
    linked = None
    if redirector.instance_id:
        linked = await db.get(Instance, redirector.instance_id)
        instance_visibility = linked.visibility if linked else None
    can_reboot, can_power_cycle = await _reboot_rights(current_user, redirector, linked, db)

    return templates.TemplateResponse(
        request,
        "pages/redirectors/detail.html",
        {
            "request": request,
            "current_user": current_user,
            "active_page": "redirectors",
            "redirector": redirector,
            "instance_visibility": instance_visibility,
            "can_reboot": can_reboot,
            "can_power_cycle": can_power_cycle,
            "now": datetime.now(),
        },
    )


@router.get("/portal/redirectors/{redirector_id}", response_class=HTMLResponse)
async def participant_redirector_detail_page(
    redirector_id: str,
    request: Request,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """Render the participant redirector detail page with stream configs."""
    svc = RedirectorService(db)
    redirector = await svc.get_redirector(redirector_id)
    if not redirector:
        raise HTTPException(status_code=404, detail="Redirector not found.")
    if not await _can_view_redirector(current_user, redirector, db):
        raise HTTPException(status_code=403, detail="Not authorized to access this redirector.")

    instance_visibility = None
    linked = None
    if redirector.instance_id:
        linked = await db.get(Instance, redirector.instance_id)
        instance_visibility = linked.visibility if linked else None
    can_reboot, can_power_cycle = await _reboot_rights(current_user, redirector, linked, db)

    return templates.TemplateResponse(
        request,
        "pages/participant/redirector_detail.html",
        {
            "request": request,
            "current_user": current_user,
            "redirector": redirector,
            "instance_visibility": instance_visibility,
            "can_reboot": can_reboot,
            "can_power_cycle": can_power_cycle,
            "now": datetime.now(),
        },
    )
