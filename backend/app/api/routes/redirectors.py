"""REST API routes for Redirector and StreamConfig management.

Authentication uses the permission system:
  - redirectors.view      — list/read own redirectors (or all if view_all)
  - redirectors.manage    — create/edit/delete/deploy own redirectors
  - redirectors.view_all  — see ALL redirectors (admin)

Owner scoping: non-admin users only see redirectors where owner_id == user.id.
Admins (with redirectors.view_all) see all redirectors.

POST / PUT / DELETE operations require the X-CSRF-Token header (enforced
by the global CSRFMiddleware — no per-route action needed).

SSH private keys are NEVER returned in responses — always "**REDACTED**".
Decrypted keys exist only as local variables inside route handlers and are
passed directly to SSHService without logging or caching.

Error mapping from SSHService exceptions:
    SSHConnectionError  → 503 Service Unavailable
    SSHAuthError        → 422 Unprocessable Entity
    NginxTestError      → 200 OK with success=False (operator must see nginx output)
    NginxReloadError    → 500 Internal Server Error
"""
import logging
from datetime import datetime, timedelta, timezone
from typing import List

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func, select, or_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.utils.clearance import require_cleared
from app.dependencies import get_db, require_permission
from app.models.user import User
from app.models.redirector import Redirector, StreamConfig
from app.services.event_service import EventService
from app.services.infra_key_service import (
    InfraKeyUnavailable, resolve_for_instance, resolve_for_redirector, template_key,
)
from app.schemas.redirector import (
    RedirectorCreate, RedirectorUpdate, RedirectorOut, RedirectorListOut,
    RedirectorFromInstance, ProvisionRedirectorRequest,
    AvailableInstanceOut, InstanceStatusOut, RedirectorTemplateOut,
    StreamConfigCreate, StreamConfigUpdate, StreamConfigContentUpdate,
    StreamConfigOut,
    DeployResult, TestConnectionResult, ConfigPreview, CheckPortRequest,
    RebootRequest, RebootResult,
)
from app.services.redirector_service import (
    RedirectorService,
    StreamSniCollisionError,
    NoBridgePortAvailableError,
)
from app.services.instance_service import InstanceService, ProvisioningRefused
from app.utils.provisioning import (
    USER_REDIRECTOR_LOCK_NS,
    ProvisioningBusy,
    get_redirector_max_per_user,
    is_admin,
    is_sponsor,
    provision_lock,
    provisioning_open,
)
from app.models.instance import Instance
from app.models.instance_template import InstanceTemplate
from app.models.cloud_init_template import CloudInitTemplate

# Cloud-init template name that identifies redirector templates by convention.
# Templates are considered redirector-eligible when is_redirector=True OR their
# linked cloud-init template name matches this constant.
REDIRECTOR_CLOUD_INIT_NAME = "Redirector Init"

# One portal-requested reboot per redirector per this many seconds (#36).
REBOOT_COOLDOWN_SECONDS = 300
from app.services.ssh_service import (
    SSHService,
    SSHConnectionError, SSHAuthError, NginxReloadError, SSHCommandError,
    run_test_connection, run_deploy_single, run_remove_single, run_deploy_all,
    run_check_port, run_check_nginx_setup, run_fix_nginx_setup,
    run_check_prereqs, run_fix_prereqs, run_deploy_infra_key,
)
from app.services.nginx_config_service import (
    generate_stream_config_preview,
    validate_custom_override,
)
from app.services.audit_service import AuditService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/redirectors", tags=["Redirectors"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _build_redirector_out(
    redirector: Redirector,
    stream_count: int | None = None,
    owner_username: str | None = None,
    instance_visibility: str | None = None,
) -> RedirectorOut:
    """Build RedirectorOut from ORM object, always redacting key fields.

    stream_count, owner_username, and instance_visibility can be passed
    explicitly to avoid lazy-loading the corresponding relationships
    (which fails outside a greenlet context after session commits have
    expired the ORM object).
    """
    if stream_count is None:
        try:
            stream_count = redirector.stream_count
        except Exception:
            stream_count = 0
    if owner_username is None:
        try:
            owner = redirector.owner
            if owner is not None:
                owner_username = owner.pandas_username or owner.email
        except Exception:
            owner_username = None
    return RedirectorOut(
        id=redirector.id,
        name=redirector.name,
        current_ip=redirector.current_ip,
        ssh_port=redirector.ssh_port,
        ssh_username=redirector.ssh_username,
        use_infrastructure_key=redirector.use_infrastructure_key,
        ssh_private_key="**REDACTED**",
        ssh_key_passphrase="**REDACTED**" if redirector.ssh_key_passphrase else None,
        nginx_stream_dir=redirector.nginx_stream_dir,
        notes=redirector.notes,
        instance_id=redirector.instance_id,
        status=redirector.status,
        os_info=redirector.os_info,
        last_deployed_at=redirector.last_deployed_at,
        last_tested_at=redirector.last_tested_at,
        last_reboot_at=redirector.last_reboot_at,
        stream_count=stream_count,
        created_at=redirector.created_at,
        updated_at=redirector.updated_at,
        owner_id=redirector.owner_id,
        owner_username=owner_username,
        visibility=redirector.visibility or "private",
        instance_visibility=instance_visibility,
    )


async def _instance_visibilities_for(
    db: AsyncSession, redirectors: list[Redirector]
) -> dict[int, str]:
    """Return {instance_id: visibility} for the linked instances of a list."""
    ids = [r.instance_id for r in redirectors if r.instance_id is not None]
    if not ids:
        return {}
    result = await db.execute(
        select(Instance.id, Instance.visibility).where(Instance.id.in_(ids))
    )
    return {row[0]: row[1] for row in result.all()}


async def _make_ssh_service(
    svc: RedirectorService,
    redirector: Redirector,
    db: AsyncSession,
) -> SSHService:
    """Decrypt SSH credentials and return an SSHService instance.

    With use_infrastructure_key=True the key comes from infra_key_service
    (template key, else the instance's event key, else the active event's;
    #147). Otherwise decrypts the redirector's Fernet-encrypted BYOD key.
    """
    if redirector.use_infrastructure_key:
        try:
            key = await resolve_for_redirector(db, redirector)
        except InfraKeyUnavailable as e:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))
        private_key_pem = key.private_key_pem
        passphrase = None
    else:
        private_key_pem = svc.get_decrypted_key(redirector)
        passphrase = svc.get_decrypted_passphrase(redirector)

    return SSHService(
        hostname=redirector.current_ip,
        port=redirector.ssh_port,
        username=redirector.ssh_username,
        private_key_pem=private_key_pem,
        passphrase=passphrase,
    )


def _ssh_connection_error(exc: SSHConnectionError) -> HTTPException:
    logger.error("SSH connection error: %s", exc)
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Could not connect to redirector. Check the IP, port, and that the host is reachable.",
    )


def _ssh_auth_error(exc: SSHAuthError) -> HTTPException:
    logger.error("SSH auth error: %s", exc)
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="SSH authentication failed. Check the private key and passphrase.",
    )


def _ssh_command_error(exc: Exception) -> HTTPException:
    logger.error("SSH command error: %s", exc)
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="An SSH command failed on the redirector. Check server logs for details.",
    )


async def _get_redirector_or_404(
    redirector_id: str, svc: RedirectorService
) -> Redirector:
    redir = await svc.get_redirector(redirector_id)
    if not redir:
        raise HTTPException(status_code=404, detail="Redirector not found.")
    return redir


async def _get_authorized_redirector(
    redirector_id: str,
    current_user: User,
    svc: RedirectorService,
    *,
    allow_public: bool = False,
    db: AsyncSession | None = None,
) -> Redirector:
    """Fetch redirector and verify the user has access.

    Admins (redirectors.view_all) always pass. Owners always pass. Sponsors
    pass when the redirector belongs to one of their invitees. When
    allow_public=True, any user who can view the list may read a public
    redirector (used by read-only routes like GET).
    """
    redir = await _get_redirector_or_404(redirector_id, svc)
    if current_user.has_permission("redirectors.view_all"):
        return redir
    if redir.owner_id == current_user.id:
        return redir
    if allow_public and redir.visibility == "public":
        return redir
    if (
        getattr(current_user, "is_sponsor_role", False)
        and redir.owner_id
        and db is not None
    ):
        owner = await db.get(User, redir.owner_id)
        if owner is not None and owner.sponsor_id == current_user.id:
            return redir
    raise HTTPException(status_code=403, detail="Not authorized to access this redirector.")


async def _get_stream_or_404(
    stream_id: str, redirector_id: str, svc: RedirectorService
) -> StreamConfig:
    stream = await svc.get_stream(stream_id, redirector_id)
    if not stream:
        raise HTTPException(status_code=404, detail="Stream config not found.")
    return stream


# ---------------------------------------------------------------------------
# Redirector CRUD
# ---------------------------------------------------------------------------

@router.get("/", response_model=RedirectorListOut)
async def list_redirectors(
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """List redirectors.

    Admins (redirectors.view_all) see every row regardless of visibility.
    Sponsors see their own, any public row, and any row owned by one of
    their invitees. Everyone else sees their own plus any public row.
    """
    svc = RedirectorService(db)
    if current_user.has_permission("redirectors.view_all"):
        redirectors = await svc.list_redirectors()
    else:
        sponsored_ids: List[int] = []
        if getattr(current_user, "is_sponsor_role", False):
            sponsored_result = await db.execute(
                select(User.id).where(User.sponsor_id == current_user.id)
            )
            sponsored_ids = [row[0] for row in sponsored_result.all()]
        redirectors = await svc.list_redirectors(
            owner_id=current_user.id,
            include_public=True,
            sponsored_owner_ids=sponsored_ids or None,
        )
    inst_vis = await _instance_visibilities_for(db, redirectors)
    return RedirectorListOut(
        redirectors=[
            _build_redirector_out(r, instance_visibility=inst_vis.get(r.instance_id))
            for r in redirectors
        ],
        total=len(redirectors),
    )


@router.post("/", response_model=RedirectorOut, status_code=status.HTTP_201_CREATED)
async def create_redirector(
    payload: RedirectorCreate,
    request: Request,
    current_user: User = Depends(require_permission("redirectors.manage")),
    db: AsyncSession = Depends(get_db),
):
    """Create a BYOD redirector.

    The provided SSH key is used once to bootstrap the event's infrastructure
    key onto the redirector. After a successful bootstrap the BYOD key is
    deleted and the redirector switches to infrastructure-key mode.
    """
    svc = RedirectorService(db)

    # Uniqueness check
    existing = await svc.get_redirector_by_name(payload.name)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A redirector named '{payload.name}' already exists.",
        )

    owner_id = current_user.id if current_user.id else None
    redirector = await svc.create_redirector({**payload.model_dump(), "owner_id": owner_id})

    # Auto-test connection to set initial status (online/offline).
    # Best-effort: redirector is already saved, so any failure here just
    # sets status to offline rather than crashing the create request.
    bootstrap_ok = False
    try:
        ssh = await _make_ssh_service(svc, redirector, db)
        result = await run_test_connection(ssh)
        new_status = "online" if result["success"] else "offline"
        await svc.update_status(redirector, new_status, os_info=result.get("os_info"))

        # Deploy infrastructure key using the one-time BYOD credentials
        if result["success"]:
            try:
                event_svc = EventService(db)
                event = await event_svc.get_active_event()
                if event and event.ssh_public_key:
                    deploy_result = await run_deploy_infra_key(ssh, event.ssh_public_key)
                    if deploy_result.get("deployed") or deploy_result.get("already_present"):
                        bootstrap_ok = True
                        await svc.clear_byod_key(redirector)
                        infra_audit = AuditService(db)
                        await infra_audit.log(
                            action="INFRA_KEY_DEPLOYED",
                            user_id=current_user.id,
                            resource_type="REDIRECTOR",
                            details={
                                "redirector_id": redirector.id,
                                "event_name": event.name,
                                "byod_key_cleared": True,
                            },
                            ip_address=request.client.host if request.client else None,
                        )
            except Exception as infra_err:
                logger.warning("Failed to deploy infrastructure key: %s", infra_err)
    except Exception as test_err:
        logger.warning("Auto-test connection failed for new redirector %s: %s", redirector.id, test_err)
        try:
            await svc.update_status(redirector, "offline")
        except Exception as inner:
            logger.warning("Failed to set offline status after test error: %s", inner)

    audit = AuditService(db)
    await audit.log(
        action="REDIRECTOR_CREATE",
        user_id=current_user.id,
        resource_type="REDIRECTOR",
        details={
            "redirector_id": redirector.id,
            "name": redirector.name,
            "type": "byod",
            "infra_key_bootstrapped": bootstrap_ok,
        },
        ip_address=request.client.host if request.client else None,
    )

    # Refresh scalar attributes expired by prior commits (update_status, audit).
    # Pass stream_count=0 to avoid lazy-loading the relationship.
    await db.refresh(redirector)
    return _build_redirector_out(redirector, stream_count=0)


def _is_redirector_template_filter():
    """SQLAlchemy filter: template is a redirector template.

    Matches when EITHER is_redirector=True OR the linked cloud-init template
    is named 'Redirector Init'.
    """
    return or_(
        InstanceTemplate.is_redirector.is_(True),
        InstanceTemplate.cloud_init_template.has(
            CloudInitTemplate.name == REDIRECTOR_CLOUD_INIT_NAME
        ),
    )


def _is_redirector_template(template: InstanceTemplate) -> bool:
    """Python-side check: is this template a redirector template?"""
    if template.is_redirector:
        return True
    if (
        template.cloud_init_template
        and template.cloud_init_template.name == REDIRECTOR_CLOUD_INIT_NAME
    ):
        return True
    return False


async def _count_user_redirector_instances(db: AsyncSession, user_id: int) -> int:
    """Live (not deleted) instances this user created from redirector templates."""
    return (await db.execute(
        select(func.count(Instance.id))
        .join(InstanceTemplate, Instance.instance_template_id == InstanceTemplate.id)
        .where(
            Instance.created_by_user_id == user_id,
            Instance.deleted_at.is_(None),
            _is_redirector_template_filter(),
        )
    )).scalar_one()


# ---------------------------------------------------------------------------
# CyberX Redirector endpoints (static paths — must precede /{redirector_id})
# ---------------------------------------------------------------------------

@router.get("/available-instances", response_model=List[AvailableInstanceOut])
async def list_available_instances(
    current_user: User = Depends(require_permission("redirectors.manage")),
    db: AsyncSession = Depends(get_db),
):
    """List ACTIVE cloud instances eligible to become CyberX redirectors.

    Returns instances from redirector templates that are not already linked
    to a managed redirector.
    """
    event_svc = EventService(db)
    event = await event_svc.get_active_event()
    if not event:
        return []

    # Subquery: instance IDs already linked to a redirector
    linked_ids = (
        select(Redirector.instance_id)
        .where(Redirector.instance_id.isnot(None))
        .scalar_subquery()
    )

    query = (
        select(Instance)
        .join(InstanceTemplate, Instance.instance_template_id == InstanceTemplate.id)
        .outerjoin(CloudInitTemplate, InstanceTemplate.cloud_init_template_id == CloudInitTemplate.id)
        .where(
            Instance.status == "ACTIVE",
            Instance.deleted_at.is_(None),
            Instance.event_id == event.id,
            _is_redirector_template_filter(),
            Instance.id.notin_(linked_ids),
        )
        .order_by(Instance.name)
    )

    # Visibility scoping:
    #   - Admins (redirectors.view_all): see everything.
    #   - Sponsors: see their own + any instance owned by a user they sponsor.
    #   - Everyone else: see their own + public instances.
    if not current_user.has_permission("redirectors.view_all"):
        conditions = [
            Instance.created_by_user_id == current_user.id,
            Instance.visibility == "public",
        ]
        if getattr(current_user, "is_sponsor_role", False):
            sponsored_ids_subq = (
                select(User.id).where(User.sponsor_id == current_user.id).scalar_subquery()
            )
            conditions.append(Instance.created_by_user_id.in_(sponsored_ids_subq))
        query = query.where(or_(*conditions))

    result = await db.execute(query)
    return [AvailableInstanceOut.model_validate(i) for i in result.scalars().all()]


@router.get("/redirector-templates", response_model=List[RedirectorTemplateOut])
async def list_redirector_templates(
    current_user: User = Depends(require_permission("redirectors.manage")),
    db: AsyncSession = Depends(get_db),
):
    """List active instance templates marked as redirector templates."""
    event_svc = EventService(db)
    event = await event_svc.get_active_event()
    if not event:
        return []

    result = await db.execute(
        select(InstanceTemplate)
        .outerjoin(CloudInitTemplate, InstanceTemplate.cloud_init_template_id == CloudInitTemplate.id)
        .where(
            InstanceTemplate.event_id == event.id,
            _is_redirector_template_filter(),
            InstanceTemplate.is_active.is_(True),
        )
        .order_by(InstanceTemplate.name)
    )
    return [RedirectorTemplateOut.model_validate(t) for t in result.scalars().all()]


@router.post("/from-instance", response_model=RedirectorOut, status_code=status.HTTP_201_CREATED)
async def create_from_instance(
    payload: RedirectorFromInstance,
    request: Request,
    current_user: User = Depends(require_permission("redirectors.manage")),
    db: AsyncSession = Depends(get_db),
):
    """Auto-create a redirector from an existing CyberX cloud instance."""
    svc = RedirectorService(db)

    # Validate instance exists and is ACTIVE
    instance = await db.get(Instance, payload.instance_id)
    if not instance or instance.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Instance not found.")
    if instance.status != "ACTIVE":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Instance is not active (status: {instance.status}).",
        )

    # Authorization: admins pass; owners pass; sponsors pass when the
    # instance belongs to one of their invitees; everyone else may use
    # the instance only when it is marked public.
    if not current_user.has_permission("redirectors.view_all"):
        is_owner = instance.created_by_user_id == current_user.id
        is_public = instance.visibility == "public"
        is_sponsor_of_owner = False
        if getattr(current_user, "is_sponsor_role", False) and instance.created_by_user_id:
            owner = await db.get(User, instance.created_by_user_id)
            is_sponsor_of_owner = bool(owner and owner.sponsor_id == current_user.id)
        if not (is_owner or is_public or is_sponsor_of_owner):
            raise HTTPException(status_code=403, detail="Not authorized to use this instance.")

    # Validate template is a redirector template
    template = None
    if instance.instance_template_id:
        result = await db.execute(
            select(InstanceTemplate)
            .options(selectinload(InstanceTemplate.cloud_init_template))
            .where(InstanceTemplate.id == instance.instance_template_id)
        )
        template = result.scalar_one_or_none()
    if not template or not _is_redirector_template(template):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="This instance was not created from a redirector template.",
        )

    # Uniqueness: no redirector already linked to this instance
    existing = await svc.get_redirector_by_instance_id(payload.instance_id)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A redirector is already linked to this instance ('{existing.name}').",
        )

    # Validate a private key exists for this instance (template key, the
    # instance's event key, or the active event's; #147)
    try:
        await resolve_for_instance(db, instance)
    except InfraKeyUnavailable as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))

    # Name uniqueness
    name = payload.name or instance.name
    existing_name = await svc.get_redirector_by_name(name)
    if existing_name:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A redirector named '{name}' already exists.",
        )

    # Visibility parity: a public instance can only host a public redirector
    # row (so every operator with access to the instance also has access to
    # the management record and its stream configs).
    effective_visibility = payload.visibility
    if instance.visibility == "public":
        if payload.visibility == "private":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    "The source instance is public, so the redirector management "
                    "row must also be public. Set visibility to public or make "
                    "the instance private first."
                ),
            )
        effective_visibility = "public"

    # Auto-populate from instance + template
    redirector = await svc.create_redirector({
        "name": name,
        "current_ip": instance.ip_address,
        "ssh_port": 22,
        "ssh_username": template.ssh_username,
        "nginx_stream_dir": payload.nginx_stream_dir,
        "notes": payload.notes,
        "owner_id": current_user.id,
        "instance_id": instance.id,
        "visibility": effective_visibility,
    })

    # Best-effort connection test
    try:
        ssh = await _make_ssh_service(svc, redirector, db)
        result = await run_test_connection(ssh)
        new_status = "online" if result["success"] else "offline"
        await svc.update_status(redirector, new_status, os_info=result.get("os_info"))
    except Exception as test_err:
        logger.warning("Auto-test failed for CyberX redirector %s: %s", redirector.id, test_err)
        try:
            await svc.update_status(redirector, "offline")
        except Exception:
            pass

    audit = AuditService(db)
    await audit.log(
        action="REDIRECTOR_CREATE_FROM_INSTANCE",
        user_id=current_user.id,
        resource_type="REDIRECTOR",
        details={
            "redirector_id": redirector.id,
            "name": redirector.name,
            "instance_id": instance.id,
            "instance_name": instance.name,
        },
        ip_address=request.client.host if request.client else None,
    )

    await db.refresh(redirector)
    return _build_redirector_out(
        redirector, stream_count=0, instance_visibility=instance.visibility
    )


@router.post("/provision-and-register", status_code=status.HTTP_201_CREATED)
async def provision_redirector_instance(
    payload: ProvisionRedirectorRequest,
    request: Request,
    current_user: User = Depends(require_cleared("redirectors.manage")),
    db: AsyncSession = Depends(get_db),
):
    """Provision a new cloud instance from a redirector template.

    Each VM costs money, so non-admins are gated (#128):
    - participants under 18 need guardian clearance (require_cleared);
    - provisioning must be open: the event's VPN is available, or the event is in
      test mode and the user is a sponsor;
    - the template's max_instances and the provider caps apply (409), checked
      under a per-template lock in InstanceService.provision_from_template;
    - at most ``redirector_max_per_user`` live redirector instances per user
      (0 = unlimited), checked and created under a per-user advisory lock.
    Admins bypass the availability gate and the per-user cap, not the provider caps.

    Returns the instance ID and status. The frontend polls /instance-status/{id}
    until ACTIVE, then calls /from-instance to complete registration.
    """
    # Validate template
    result = await db.execute(
        select(InstanceTemplate)
        .options(
            selectinload(InstanceTemplate.cloud_init_template),
            selectinload(InstanceTemplate.event),
        )
        .where(InstanceTemplate.id == payload.template_id)
    )
    template = result.scalar_one_or_none()
    if not template or not _is_redirector_template(template) or not template.is_active:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid or inactive redirector template.",
        )

    event = template.event
    if not event or not event.is_active or event.is_archived:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="This template's event is not the active event.",
        )
    # The new instance gets the template's key if it has one, else the
    # event key (#147); the portal needs the matching private key to manage it.
    if not template_key(template) and not event.ssh_private_key:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Neither this template nor the active event has an SSH key pair.",
        )

    admin = is_admin(current_user)
    if not admin and not provisioning_open(current_user, event):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Redirector provisioning is not available yet for {event.name}.",
        )

    # A test-mode sponsor rehearsal still gets a VPN, as for participant instances.
    rehearsal = bool(not event.vpn_available and event.test_mode and is_sponsor(current_user))

    limit = 0 if admin else await get_redirector_max_per_user(db)
    user_id = current_user.id
    try:
        async with provision_lock(db, USER_REDIRECTOR_LOCK_NS, current_user.id):
            count_before = await _count_user_redirector_instances(db, current_user.id)
            if limit and count_before >= limit:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"You already have {count_before} redirector instance(s); "
                        f"the limit is {limit}. Delete one before creating another."
                    ),
                )
            try:
                # Checks the template and provider caps under the template lock
                # (lock order: this per-user lock, then the template lock).
                instance = await InstanceService(db).provision_from_template(
                    template_id=payload.template_id,
                    name=payload.name,
                    assigned_to_user_id=current_user.id,
                    created_by_user_id=current_user.id,
                    test_mode_rehearsal=rehearsal,
                )
            except ProvisioningRefused as e:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
            except ProvisioningBusy:
                raise  # template lock timed out; handled below
            except ValueError as e:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
            except Exception:
                # payload/user_id, not ORM attributes: a failed create rolls the
                # session back (to release its VPN, #46), expiring loaded rows.
                logger.exception(
                    "Failed to provision redirector instance (template %s, user %s)",
                    payload.template_id, user_id,
                )
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Failed to provision redirector instance.",
                )
    except ProvisioningBusy:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Another request for this redirector is still being processed. Try again in a moment.",
        )

    audit = AuditService(db)
    await audit.log(
        action="REDIRECTOR_INSTANCE_PROVISIONED",
        user_id=current_user.id,
        resource_type="INSTANCE",
        details={
            "instance_id": instance.id,
            "template_id": template.id,
            "template_name": template.name,
            "name": payload.name,
            "provider": template.provider,
            "per_user_count_before": count_before,
            "limit": limit,
            **({"test_mode_rehearsal": True} if rehearsal else {}),
        },
        ip_address=request.client.host if request.client else None,
    )

    return InstanceStatusOut(
        id=instance.id,
        name=instance.name,
        ip_address=instance.ip_address,
        status=instance.status,
        visibility=instance.visibility or "private",
    )


@router.get("/instance-status/{instance_id}", response_model=InstanceStatusOut)
async def get_instance_status(
    instance_id: int,
    current_user: User = Depends(require_permission("redirectors.manage")),
    db: AsyncSession = Depends(get_db),
):
    """Poll instance provisioning status. Used by frontend during CyberX flow."""
    instance = await db.get(Instance, instance_id)
    if not instance or instance.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Instance not found.")
    if not current_user.has_permission("redirectors.view_all") and instance.created_by_user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized.")

    # Trigger a status sync from the cloud provider
    try:
        instance_svc = InstanceService(db)
        await instance_svc.sync_instance_status(instance)
        await db.refresh(instance)
    except Exception as e:
        logger.warning("Failed to sync instance %s status: %s", instance_id, e)

    return InstanceStatusOut(
        id=instance.id,
        name=instance.name,
        ip_address=instance.ip_address,
        status=instance.status,
        visibility=instance.visibility or "private",
    )


@router.get("/{redirector_id}", response_model=RedirectorOut)
async def get_redirector(
    redirector_id: str,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """Get a single redirector with its stream count.

    Non-owners may fetch a redirector when its visibility is 'public';
    mutating routes below still require owner or admin permissions.
    """
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    inst_vis: str | None = None
    if redirector.instance_id:
        linked_instance = await db.get(Instance, redirector.instance_id)
        inst_vis = linked_instance.visibility if linked_instance else None
    return _build_redirector_out(redirector, instance_visibility=inst_vis)


@router.put("/{redirector_id}", response_model=RedirectorOut)
async def update_redirector(
    redirector_id: str,
    payload: RedirectorUpdate,
    request: Request,
    current_user: User = Depends(require_permission("redirectors.manage")),
    db: AsyncSession = Depends(get_db),
):
    """
    Update a redirector. Omit ssh_private_key to keep the existing key.
    Send an empty string for ssh_key_passphrase to clear it.
    """
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(redirector_id, current_user, svc, db=db)

    update_data = payload.model_dump(exclude_unset=True)

    # Visibility parity: if the linked instance is public, this row must
    # remain public too, otherwise other operators would lose access to the
    # management record for a resource they can still see.
    if update_data.get("visibility") == "private" and redirector.instance_id:
        linked_instance = await db.get(Instance, redirector.instance_id)
        if linked_instance is not None and linked_instance.visibility == "public":
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    "The linked instance is public, so this redirector must also "
                    "be public. Make the instance private first, or delete the "
                    "redirector, before setting the redirector to private."
                ),
            )

    try:
        redirector = await svc.update_redirector(redirector, update_data)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))

    audit = AuditService(db)
    await audit.log(
        action="REDIRECTOR_UPDATE",
        user_id=current_user.id,
        resource_type="REDIRECTOR",
        details={"redirector_id": redirector_id},
        ip_address=request.client.host if request.client else None,
    )

    inst_vis: str | None = None
    if redirector.instance_id:
        linked_instance = await db.get(Instance, redirector.instance_id)
        inst_vis = linked_instance.visibility if linked_instance else None
    return _build_redirector_out(redirector, instance_visibility=inst_vis)


@router.delete("/{redirector_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_redirector(
    redirector_id: str,
    request: Request,
    current_user: User = Depends(require_permission("redirectors.manage")),
    db: AsyncSession = Depends(get_db),
):
    """Delete a redirector and all its stream configs (cascade). Does not remove remote files."""
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(redirector_id, current_user, svc, db=db)
    name = redirector.name
    await svc.delete_redirector(redirector)

    audit = AuditService(db)
    await audit.log(
        action="REDIRECTOR_DELETE",
        user_id=current_user.id,
        resource_type="REDIRECTOR",
        details={"redirector_id": redirector_id, "name": name},
        ip_address=request.client.host if request.client else None,
    )


# ---------------------------------------------------------------------------
# SSH operations on redirectors
# ---------------------------------------------------------------------------

@router.post("/{redirector_id}/test-connection", response_model=TestConnectionResult)
async def test_connection(
    redirector_id: str,
    request: Request,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """
    SSH connect to the redirector and verify nginx stream module presence.
    Updates the redirector status (online/offline) and last_tested_at.

    Read-only probe: anyone who can view the redirector (including public
    rows and sponsors viewing their invitees' rows) may run it.
    """
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    ssh = await _make_ssh_service(svc, redirector, db)

    try:
        result = await run_test_connection(ssh)
    except SSHConnectionError as e:
        await svc.update_status(redirector, "offline")
        raise _ssh_connection_error(e)
    except SSHAuthError as e:
        await svc.update_status(redirector, "offline")
        raise _ssh_auth_error(e)
    except (NginxReloadError, SSHCommandError) as e:
        await svc.update_status(redirector, "offline")
        raise _ssh_command_error(e)

    new_status = "online" if result["success"] else "offline"
    await svc.update_status(redirector, new_status, os_info=result.get("os_info"))

    audit = AuditService(db)
    await audit.log(
        action="REDIRECTOR_TEST",
        user_id=current_user.id,
        resource_type="REDIRECTOR",
        details={
            "redirector_id": redirector_id,
            "success": result["success"],
            "stream_module_present": result.get("stream_module_present"),
        },
        ip_address=request.client.host if request.client else None,
    )

    return TestConnectionResult(**result)


_PROVIDER_NAMES = {"digitalocean": "DigitalOcean", "openstack": "OpenStack"}


def _reboot_refusal_response(provider: str, refused) -> tuple[int, str]:
    """(status, message) for a failed reboot (#152): say why when the provider did,
    so a permission problem isn't presented as "try again"."""
    name = _PROVIDER_NAMES.get(provider, provider)
    kind = refused.kind if refused is not None else None
    if kind == "permission":
        fix = (" The DigitalOcean API token needs the droplet update scope."
               if provider == "digitalocean" else "")
        return 502, (f"{name} didn't allow the reboot: the portal's API credentials aren't "
                     f"permitted to reboot servers. An admin needs to fix that.{fix}")
    if kind == "busy":
        return 409, f"{name} is still busy with this server. Try again in a minute."
    if kind == "not_found":
        return 409, f"The redirector's cloud server no longer exists at {name}."
    if kind == "other_environment":
        return 409, "This server belongs to another environment, so this portal won't reboot it."
    return 502, "The cloud provider didn't accept the reboot. Try again shortly."


@router.post("/{redirector_id}/reboot", response_model=RebootResult)
async def reboot_redirector(
    redirector_id: str,
    request: Request,
    payload: RebootRequest | None = None,
    current_user: User = Depends(require_permission("redirectors.manage")),
    db: AsyncSession = Depends(get_db),
):
    """Reboot a CyberX-provisioned redirector through its cloud provider (#36).

    For when SSH is unreachable, so it never uses SSH. Allowed for the owner,
    the owner's sponsor and admins; public visibility doesn't grant it. A hard
    power-cycle is admin-only. 409 for BYOD redirectors (no linked instance) or
    an instance that's gone; 429 within the cooldown. The status becomes
    "unknown" until the next connection test.
    """
    hard = bool(payload and payload.hard)
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(redirector_id, current_user, svc, db=db)
    if hard and not is_admin(current_user):
        raise HTTPException(status_code=403, detail="Only admins can power-cycle a redirector.")
    if redirector.instance_id is None:
        raise HTTPException(
            status_code=409,
            detail="This redirector isn't a CyberX-provisioned instance; reboot it through your own provider.",
        )
    instance = await db.get(Instance, redirector.instance_id)
    if instance is None or instance.status == "DELETED" or not instance.provider_instance_id:
        raise HTTPException(status_code=409, detail="The redirector's cloud instance no longer exists.")
    provider, provider_id, instance_id = instance.provider, instance.provider_instance_id, instance.id

    # Claim the cooldown atomically, so two clicks can't both reboot.
    now = datetime.now(timezone.utc)
    previous = redirector.last_reboot_at
    claimed = await db.execute(
        update(Redirector)
        .where(
            Redirector.id == redirector_id,
            or_(Redirector.last_reboot_at.is_(None),
                Redirector.last_reboot_at < now - timedelta(seconds=REBOOT_COOLDOWN_SECONDS)),
        )
        .values(last_reboot_at=now)
        .execution_options(synchronize_session=False)
    )
    if (claimed.rowcount or 0) == 0:
        await db.rollback()
        raise HTTPException(
            status_code=429,
            detail=f"This redirector was rebooted less than {REBOOT_COOLDOWN_SECONDS // 60} minutes ago. "
                   "Give it a few minutes to come back, then test the connection.",
        )
    await db.commit()

    from app.services.cloud_provider_factory import CloudProviderFactory
    from app.services.cloud_provider_protocol import RebootRefused
    refused: RebootRefused | None = None
    try:
        ok = await CloudProviderFactory.get_provider(provider, db).reboot_instance(provider_id, hard=hard)
    except RebootRefused as e:
        logger.error("Reboot of redirector %s refused (%s): %s", redirector_id, e.kind, e)
        ok, refused = False, e
    except Exception as e:  # provider misconfigured or unreachable
        logger.error("Reboot of redirector %s failed: %s", redirector_id, e)
        ok = False

    if not ok:
        # Give the cooldown back: nothing was rebooted.
        await db.execute(
            update(Redirector).where(Redirector.id == redirector_id)
            .values(last_reboot_at=previous).execution_options(synchronize_session=False)
        )
        await db.commit()
        status_code, detail = _reboot_refusal_response(provider, refused)
        raise HTTPException(status_code=status_code, detail=detail)

    await db.execute(
        update(Redirector).where(Redirector.id == redirector_id)
        .values(status="unknown").execution_options(synchronize_session=False)
    )
    await AuditService(db).log(
        action="REDIRECTOR_REBOOT",
        user_id=current_user.id,
        resource_type="REDIRECTOR",
        details={"redirector_id": redirector_id, "instance_id": instance_id,
                 "provider": provider, "hard": hard},
        ip_address=request.client.host if request.client else None,
    )
    await db.commit()
    kind = "Power-cycle" if hard else "Reboot"
    return RebootResult(
        success=True,
        message=f"{kind} requested. The redirector should be back in a minute or two; then test the connection.",
        hard=hard,
        cooldown_seconds=REBOOT_COOLDOWN_SECONDS,
    )


@router.post("/{redirector_id}/check-nginx-setup")
async def check_nginx_setup(
    redirector_id: str,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """
    SSH into the redirector and check for common nginx config issues:
    default site active (port 80) and stream block presence.

    Read-only probe: open to anyone who can view the redirector.
    """
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    ssh = await _make_ssh_service(svc, redirector, db)
    try:
        return await run_check_nginx_setup(ssh)
    except SSHConnectionError as e:
        raise _ssh_connection_error(e)
    except SSHAuthError as e:
        raise _ssh_auth_error(e)
    except (SSHCommandError, NginxReloadError) as e:
        raise _ssh_command_error(e)


@router.post("/{redirector_id}/fix-nginx-setup")
async def fix_nginx_setup(
    redirector_id: str,
    current_user: User = Depends(require_permission("redirectors.manage")),
    db: AsyncSession = Depends(get_db),
):
    """
    SSH into the redirector and fix common nginx config issues:
    remove sites-enabled/default, add stream block to nginx.conf, reload nginx.

    Requires additional sudoers entry on the redirector:
        <user> ALL=(ALL) NOPASSWD: /bin/bash /tmp/.cyberx_nginx_fix.sh
    """
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(redirector_id, current_user, svc, db=db)
    ssh = await _make_ssh_service(svc, redirector, db)
    try:
        return await run_fix_nginx_setup(ssh, redirector.nginx_stream_dir)
    except SSHConnectionError as e:
        raise _ssh_connection_error(e)
    except SSHAuthError as e:
        raise _ssh_auth_error(e)
    except (SSHCommandError, NginxReloadError) as e:
        raise _ssh_command_error(e)
    except (FileNotFoundError, OSError) as e:
        return {
            "success": False,
            "message": f"Fix script failed: {e}. Ensure the SSH user has sudo permissions.",
        }


@router.post("/{redirector_id}/check-prereqs")
async def check_prereqs(
    redirector_id: str,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """Check that all CyberX prerequisites are met on the redirector.

    Read-only probe: open to anyone who can view the redirector.
    """
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    ssh = await _make_ssh_service(svc, redirector, db)
    try:
        return await run_check_prereqs(ssh, redirector.nginx_stream_dir)
    except SSHConnectionError as e:
        raise _ssh_connection_error(e)
    except SSHAuthError as e:
        raise _ssh_auth_error(e)
    except (SSHCommandError, NginxReloadError) as e:
        raise _ssh_command_error(e)


@router.post("/{redirector_id}/fix-prereqs")
async def fix_prereqs(
    redirector_id: str,
    current_user: User = Depends(require_permission("redirectors.manage")),
    db: AsyncSession = Depends(get_db),
):
    """
    Attempt to automatically satisfy CyberX prerequisites on the redirector.
    Requires the SSH user to have sudo access (NOPASSWD preferred).
    """
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(redirector_id, current_user, svc, db=db)
    ssh = await _make_ssh_service(svc, redirector, db)
    try:
        return await run_fix_prereqs(ssh, redirector.nginx_stream_dir)
    except SSHConnectionError as e:
        raise _ssh_connection_error(e)
    except SSHAuthError as e:
        raise _ssh_auth_error(e)
    except (SSHCommandError, NginxReloadError) as e:
        raise _ssh_command_error(e)


@router.post("/{redirector_id}/check-port")
async def check_port(
    redirector_id: str,
    body: CheckPortRequest,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """
    SSH into the redirector and check whether a port is already in use.
    Returns: {"in_use": bool, "listeners": [...], "message": str}

    Read-only probe: open to anyone who can view the redirector.
    """
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    ssh = await _make_ssh_service(svc, redirector, db)

    try:
        result = await run_check_port(ssh, body.port, body.protocol)
    except SSHConnectionError as e:
        raise _ssh_connection_error(e)
    except SSHAuthError as e:
        raise _ssh_auth_error(e)
    except (SSHCommandError, NginxReloadError) as e:
        raise _ssh_command_error(e)

    return result


@router.post("/{redirector_id}/deploy-all", response_model=DeployResult)
async def deploy_all(
    redirector_id: str,
    request: Request,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """
    Enable and deploy all stream configs for this redirector:
    mark all as enabled, write configs, remove orphans, reload nginx.

    Stream-level operation: open to any viewer (owner, admin, sponsor of
    invitee, or anyone viewing a public row).
    """
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    streams = await svc.list_streams(redirector_id)

    # Mark all streams as enabled before deploying
    for s in streams:
        await svc.update_stream(s, {"enabled": True})

    ssh = await _make_ssh_service(svc, redirector, db)

    try:
        result = await run_deploy_all(ssh, redirector.nginx_stream_dir, streams)
    except SSHConnectionError as e:
        await svc.update_status(redirector, "offline")
        raise _ssh_connection_error(e)
    except SSHAuthError as e:
        raise _ssh_auth_error(e)
    except (NginxReloadError, SSHCommandError) as e:
        raise _ssh_command_error(e)

    if result["success"]:
        await svc.update_status(redirector, "online")
        await svc.update_deployed_at(redirector)
        # Mark enabled streams as deployed, disabled as not deployed
        for s in streams:
            await svc.update_stream(s, {"deployed": s.enabled})

    audit = AuditService(db)
    await audit.log(
        action="REDIRECTOR_DEPLOY_ALL",
        user_id=current_user.id,
        resource_type="REDIRECTOR",
        details={
            "redirector_id": redirector_id,
            "success": result["success"],
            "files_written": result["files_written"],
            "files_deleted": result["files_deleted"],
        },
        ip_address=request.client.host if request.client else None,
    )

    return DeployResult(**result)


@router.post("/{redirector_id}/disable-all", response_model=DeployResult)
async def disable_all(
    redirector_id: str,
    request: Request,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """
    Disable all streams for this redirector:
    mark all as disabled, remove all config files, reload nginx.

    Stream-level operation: open to any viewer.
    """
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    streams = await svc.list_streams(redirector_id)

    # Mark all streams as disabled before deploying
    for s in streams:
        await svc.update_stream(s, {"enabled": False})

    ssh = await _make_ssh_service(svc, redirector, db)

    try:
        result = await run_deploy_all(ssh, redirector.nginx_stream_dir, streams)
    except SSHConnectionError as e:
        await svc.update_status(redirector, "offline")
        raise _ssh_connection_error(e)
    except SSHAuthError as e:
        raise _ssh_auth_error(e)
    except (NginxReloadError, SSHCommandError) as e:
        raise _ssh_command_error(e)

    if result["success"]:
        for s in streams:
            await svc.update_stream(s, {"deployed": False})

    audit = AuditService(db)
    await audit.log(
        action="REDIRECTOR_DISABLE_ALL",
        user_id=current_user.id,
        resource_type="REDIRECTOR",
        details={
            "redirector_id": redirector_id,
            "success": result["success"],
            "files_deleted": result["files_deleted"],
        },
        ip_address=request.client.host if request.client else None,
    )

    return DeployResult(**result)


# ---------------------------------------------------------------------------
# StreamConfig CRUD
# ---------------------------------------------------------------------------

@router.get("/{redirector_id}/streams", response_model=List[StreamConfigOut])
async def list_streams(
    redirector_id: str,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """List all stream configs for a redirector."""
    svc = RedirectorService(db)
    await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    streams = await svc.list_streams(redirector_id)
    return [StreamConfigOut.model_validate(s) for s in streams]


@router.post(
    "/{redirector_id}/streams",
    response_model=StreamConfigOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_stream(
    redirector_id: str,
    payload: StreamConfigCreate,
    request: Request,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """Create a stream config for a redirector (does not deploy immediately).

    Stream-level operation: open to any viewer.
    """
    svc = RedirectorService(db)
    await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    try:
        stream = await svc.create_stream(redirector_id, payload.model_dump())
    except StreamSniCollisionError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except NoBridgePortAvailableError as e:
        raise HTTPException(status_code=status.HTTP_507_INSUFFICIENT_STORAGE, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))

    audit = AuditService(db)
    await audit.log(
        action="STREAM_CREATE",
        user_id=current_user.id,
        resource_type="STREAM_CONFIG",
        details={
            "stream_id": stream.id,
            "redirector_id": redirector_id,
            "name": stream.name,
            "protocol": stream.protocol,
        },
        ip_address=request.client.host if request.client else None,
    )

    return StreamConfigOut.model_validate(stream)


@router.get("/{redirector_id}/streams/{stream_id}", response_model=StreamConfigOut)
async def get_stream(
    redirector_id: str,
    stream_id: str,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """Get a single stream config. Open to any viewer of the redirector."""
    svc = RedirectorService(db)
    await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    stream = await _get_stream_or_404(stream_id, redirector_id, svc)
    return StreamConfigOut.model_validate(stream)


# Fields on a stream whose change alters the generated nginx config and
# therefore requires a redeploy to keep the redirector file in sync.
_DEPLOY_SENSITIVE_FIELDS = frozenset({
    "protocol", "listen_port", "cs_ip", "cs_port",
    "access_control_enabled", "allowed_cidrs",
    "ssl_enabled", "ssl_cert_path", "ssl_key_path",
    "ssl_protocols", "ssl_ciphers",
    "custom_config_override",
    "sni_hostname",
})


async def _deploy_stream(ssh, svc: RedirectorService, redirector: Redirector, stream: StreamConfig) -> dict:
    """Deploy a single stream, routing SNI streams through deploy_all.

    SNI-routed streams can't be deployed in isolation because the per-port
    SNI router file (cyberx_sni_<port>.conf) and the decoy http conf
    depend on the full set of SNI streams across the redirector. Routing
    through deploy_all rebuilds those artifacts atomically. Legacy
    streams continue to use the cheaper single-file path.
    """
    if getattr(stream, "sni_hostname", None):
        all_streams = await svc.list_streams(redirector.id)
        return await run_deploy_all(ssh, redirector.nginx_stream_dir, all_streams)
    return await run_deploy_single(ssh, redirector.nginx_stream_dir, stream)


async def _remove_stream_file(
    ssh, svc: RedirectorService, redirector: Redirector, stream: StreamConfig
) -> dict:
    """Remove a single stream file, routing SNI streams through deploy_all.

    Caller must mark the stream disabled in the DB BEFORE invoking this
    helper so deploy_all sees the stream as no-longer-enabled and rebuilds
    the router file without its hostname.
    """
    if getattr(stream, "sni_hostname", None):
        all_streams = await svc.list_streams(redirector.id)
        return await run_deploy_all(ssh, redirector.nginx_stream_dir, all_streams)
    return await run_remove_single(
        ssh, redirector.nginx_stream_dir, stream.id, stream.name
    )


@router.put("/{redirector_id}/streams/{stream_id}", response_model=StreamConfigOut)
async def update_stream(
    redirector_id: str,
    stream_id: str,
    payload: StreamConfigUpdate,
    request: Request,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """Update a stream config. Auto-redeploys when the change affects the
    generated nginx file AND the stream is currently deployed — this keeps
    the redirector's on-disk file in sync with the DB and avoids silent
    drift. Renames and notes are cosmetic and skip the redeploy.

    Stream-level operation: open to any viewer of the redirector.
    """
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    stream = await _get_stream_or_404(stream_id, redirector_id, svc)
    changes = payload.model_dump(exclude_unset=True)
    was_deployed = bool(stream.deployed)
    try:
        stream = await svc.update_stream(stream, changes)
    except StreamSniCollisionError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))

    # Redeploy if this edit touched a deploy-sensitive field and the stream
    # is currently live on the redirector. Best-effort: on SSH or nginx -t
    # failure, the DB update stays and the stream is marked not-deployed so
    # the UI can prompt the operator to retry.
    deploy_result = None
    touched_sensitive = bool(_DEPLOY_SENSITIVE_FIELDS & set(changes.keys()))
    if was_deployed and stream.enabled and touched_sensitive:
        try:
            ssh = await _make_ssh_service(svc, redirector, db)
            deploy_result = await _deploy_stream(ssh, svc, redirector, stream)
            if deploy_result["success"]:
                await svc.update_deployed_at(redirector)
                await svc.update_stream(stream, {"deployed": True})
            else:
                await svc.update_stream(stream, {"deployed": False})
        except (SSHConnectionError, SSHAuthError, NginxReloadError, SSHCommandError) as e:
            logger.warning(
                "Auto-redeploy after stream update failed for %s: %s", stream_id, e
            )
            await svc.update_stream(stream, {"deployed": False})

    audit = AuditService(db)
    await audit.log(
        action="STREAM_UPDATE",
        user_id=current_user.id,
        resource_type="STREAM_CONFIG",
        details={
            "stream_id": stream_id,
            "redirector_id": redirector_id,
            "fields": sorted(changes.keys()),
            "auto_redeployed": deploy_result is not None,
            "redeploy_success": (deploy_result or {}).get("success"),
        },
        ip_address=request.client.host if request.client else None,
    )

    return StreamConfigOut.model_validate(stream)


@router.delete(
    "/{redirector_id}/streams/{stream_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_stream(
    redirector_id: str,
    stream_id: str,
    request: Request,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """Delete a stream config from the database and remove the config file from the redirector.

    Stream-level operation: open to any viewer of the redirector.
    """
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    stream = await _get_stream_or_404(stream_id, redirector_id, svc)
    name = stream.name
    was_sni = bool(stream.sni_hostname)

    # Delete from the DB first so the SNI router rebuild (via deploy_all)
    # naturally drops this stream's hostname from the map. For legacy
    # streams we just remove the single file; for SNI we run a full
    # redeploy on the remaining streams so the router is regenerated and
    # the decoy conf is cleaned up if this was the last SNI stream.
    await svc.delete_stream(stream)
    try:
        ssh = await _make_ssh_service(svc, redirector, db)
        if was_sni:
            remaining = await svc.list_streams(redirector_id)
            await run_deploy_all(ssh, redirector.nginx_stream_dir, remaining)
        else:
            await run_remove_single(ssh, redirector.nginx_stream_dir, stream_id, name)
    except Exception as e:
        logger.warning("Failed to remove stream file from redirector during delete: %s", e)

    audit = AuditService(db)
    await audit.log(
        action="STREAM_DELETE",
        user_id=current_user.id,
        resource_type="STREAM_CONFIG",
        details={"stream_id": stream_id, "redirector_id": redirector_id, "name": name},
        ip_address=request.client.host if request.client else None,
    )


# ---------------------------------------------------------------------------
# SSH operations on individual streams
# ---------------------------------------------------------------------------

@router.get(
    "/{redirector_id}/streams/{stream_id}/preview",
    response_model=ConfigPreview,
)
async def preview_stream(
    redirector_id: str,
    stream_id: str,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """Return the generated nginx config text without performing any SSH operation."""
    svc = RedirectorService(db)
    await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    stream = await _get_stream_or_404(stream_id, redirector_id, svc)
    content = generate_stream_config_preview(stream)
    return ConfigPreview(filename=stream.filename, content=content)


@router.put(
    "/{redirector_id}/streams/{stream_id}/config",
    response_model=DeployResult,
)
async def update_stream_config(
    redirector_id: str,
    stream_id: str,
    payload: StreamConfigContentUpdate,
    request: Request,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """Install a hand-edited nginx config as a custom override and immediately
    deploy it to the redirector.

    Flow: validate → persist override in DB → SFTP write → nginx -t → reload
    (with rollback of the on-disk file on nginx -t failure). On deploy
    failure, the DB override is kept so the operator can keep editing, but
    the stream is marked not-deployed.

    Stream-level operation: open to any viewer of the redirector.
    """
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    stream = await _get_stream_or_404(stream_id, redirector_id, svc)

    try:
        validate_custom_override(payload.content)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))

    stream = await svc.update_stream(
        stream, {"custom_config_override": payload.content, "enabled": True}
    )

    try:
        ssh = await _make_ssh_service(svc, redirector, db)
        result = await _deploy_stream(ssh, svc, redirector, stream)
    except SSHConnectionError as e:
        await svc.update_stream(stream, {"deployed": False})
        raise _ssh_connection_error(e)
    except SSHAuthError as e:
        await svc.update_stream(stream, {"deployed": False})
        raise _ssh_auth_error(e)
    except (NginxReloadError, SSHCommandError) as e:
        await svc.update_stream(stream, {"deployed": False})
        raise _ssh_command_error(e)

    if result["success"]:
        await svc.update_deployed_at(redirector)
        await svc.update_stream(stream, {"deployed": True})
    else:
        await svc.update_stream(stream, {"deployed": False})

    audit = AuditService(db)
    await audit.log(
        action="STREAM_CONFIG_OVERRIDE_SET",
        user_id=current_user.id,
        resource_type="STREAM_CONFIG",
        details={
            "stream_id": stream_id,
            "redirector_id": redirector_id,
            "override_bytes": len(payload.content.encode("utf-8")),
            "deploy_success": result["success"],
        },
        ip_address=request.client.host if request.client else None,
    )

    return DeployResult(**result)


@router.delete(
    "/{redirector_id}/streams/{stream_id}/config",
    response_model=DeployResult,
)
async def reset_stream_config(
    redirector_id: str,
    stream_id: str,
    request: Request,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """Clear a stream's custom override and re-deploy the generated config
    so the on-disk file on the redirector matches the structured fields.

    Stream-level operation: open to any viewer of the redirector.
    """
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    stream = await _get_stream_or_404(stream_id, redirector_id, svc)

    had_override = bool(stream.custom_config_override)
    stream = await svc.update_stream(stream, {"custom_config_override": None})

    try:
        ssh = await _make_ssh_service(svc, redirector, db)
        result = await _deploy_stream(ssh, svc, redirector, stream)
    except SSHConnectionError as e:
        await svc.update_stream(stream, {"deployed": False})
        raise _ssh_connection_error(e)
    except SSHAuthError as e:
        await svc.update_stream(stream, {"deployed": False})
        raise _ssh_auth_error(e)
    except (NginxReloadError, SSHCommandError) as e:
        await svc.update_stream(stream, {"deployed": False})
        raise _ssh_command_error(e)

    if result["success"]:
        await svc.update_deployed_at(redirector)
        await svc.update_stream(stream, {"deployed": True})
    else:
        await svc.update_stream(stream, {"deployed": False})

    audit = AuditService(db)
    await audit.log(
        action="STREAM_CONFIG_OVERRIDE_RESET",
        user_id=current_user.id,
        resource_type="STREAM_CONFIG",
        details={
            "stream_id": stream_id,
            "redirector_id": redirector_id,
            "had_override": had_override,
            "deploy_success": result["success"],
        },
        ip_address=request.client.host if request.client else None,
    )

    return DeployResult(**result)


@router.post("/{redirector_id}/streams/{stream_id}/enable", response_model=DeployResult)
async def enable_stream(
    redirector_id: str,
    stream_id: str,
    request: Request,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """
    Mark a stream as enabled, write its config file to the redirector, and reload nginx.
    Rolls back (deletes the file) if nginx -t fails — stream stays enabled in DB on rollback
    so the operator can fix the config and retry.

    Stream-level operation: open to any viewer of the redirector.
    """
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    stream = await _get_stream_or_404(stream_id, redirector_id, svc)

    stream = await svc.update_stream(stream, {"enabled": True})
    ssh = await _make_ssh_service(svc, redirector, db)

    try:
        result = await _deploy_stream(ssh, svc, redirector, stream)
    except SSHConnectionError as e:
        raise _ssh_connection_error(e)
    except SSHAuthError as e:
        raise _ssh_auth_error(e)
    except (NginxReloadError, SSHCommandError) as e:
        raise _ssh_command_error(e)

    if result["success"]:
        await svc.update_deployed_at(redirector)
        await svc.update_stream(stream, {"deployed": True})

    audit = AuditService(db)
    await audit.log(
        action="STREAM_ENABLE",
        user_id=current_user.id,
        resource_type="STREAM_CONFIG",
        details={
            "stream_id": stream_id,
            "redirector_id": redirector_id,
            "success": result["success"],
        },
        ip_address=request.client.host if request.client else None,
    )

    return DeployResult(**result)


@router.post("/{redirector_id}/streams/{stream_id}/deploy", response_model=DeployResult)
async def deploy_stream(
    redirector_id: str,
    stream_id: str,
    request: Request,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """
    Write a single stream config file to the redirector and reload nginx.
    Rolls back (deletes the file) if nginx -t fails.
    Returns HTTP 200 with success=False if nginx test fails (operator sees output).

    Stream-level operation: open to any viewer of the redirector.
    """
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    stream = await _get_stream_or_404(stream_id, redirector_id, svc)

    if not stream.enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Stream is disabled. Enable it before deploying.",
        )

    ssh = await _make_ssh_service(svc, redirector, db)

    try:
        result = await _deploy_stream(ssh, svc, redirector, stream)
    except SSHConnectionError as e:
        raise _ssh_connection_error(e)
    except SSHAuthError as e:
        raise _ssh_auth_error(e)
    except (NginxReloadError, SSHCommandError) as e:
        raise _ssh_command_error(e)

    if result["success"]:
        await svc.update_deployed_at(redirector)
        await svc.update_stream(stream, {"deployed": True})

    audit = AuditService(db)
    await audit.log(
        action="STREAM_DEPLOY",
        user_id=current_user.id,
        resource_type="STREAM_CONFIG",
        details={
            "stream_id": stream_id,
            "redirector_id": redirector_id,
            "success": result["success"],
        },
        ip_address=request.client.host if request.client else None,
    )

    return DeployResult(**result)


@router.post("/{redirector_id}/streams/{stream_id}/remove", response_model=DeployResult)
async def remove_stream_file(
    redirector_id: str,
    stream_id: str,
    request: Request,
    current_user: User = Depends(require_permission("redirectors.view")),
    db: AsyncSession = Depends(get_db),
):
    """
    Remove a stream config file from the redirector and reload nginx.
    Does not delete the StreamConfig from the database — use DELETE for that.

    Stream-level operation: open to any viewer of the redirector.
    """
    svc = RedirectorService(db)
    redirector = await _get_authorized_redirector(
        redirector_id, current_user, svc, allow_public=True, db=db
    )
    stream = await _get_stream_or_404(stream_id, redirector_id, svc)
    ssh = await _make_ssh_service(svc, redirector, db)

    # For SNI streams, mark disabled BEFORE the helper runs so deploy_all
    # sees the correct state and rebuilds the per-port router file without
    # this hostname. For legacy streams the helper uses run_remove_single
    # and this flip is harmless (it matches what the success branch would
    # have set below).
    stream = await svc.update_stream(stream, {"enabled": False})

    try:
        result = await _remove_stream_file(ssh, svc, redirector, stream)
    except SSHConnectionError as e:
        raise _ssh_connection_error(e)
    except SSHAuthError as e:
        raise _ssh_auth_error(e)
    except (NginxReloadError, SSHCommandError) as e:
        raise _ssh_command_error(e)

    if result["success"]:
        await svc.update_stream(stream, {"deployed": False})

    audit = AuditService(db)
    await audit.log(
        action="STREAM_DISABLE",
        user_id=current_user.id,
        resource_type="STREAM_CONFIG",
        details={
            "stream_id": stream_id,
            "redirector_id": redirector_id,
            "success": result["success"],
        },
        ip_address=request.client.host if request.client else None,
    )

    return DeployResult(**result)
