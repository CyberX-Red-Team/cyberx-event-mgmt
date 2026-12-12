"""Participant self-service instance provisioning routes."""
import logging
from typing import Optional, List
from pydantic import BaseModel

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_
from sqlalchemy.orm import selectinload

from app.api.utils.clearance import require_cleared
from app.dependencies import get_db, require_permission
from app.api.exceptions import not_found, bad_request, conflict, forbidden, server_error
from app.services.audit_service import AuditService
from app.models.user import User
from app.models.event import Event
from app.models.instance import Instance
from app.services.instance_service import (
    InstanceDeletionError,
    InstanceService,
    ProvisioningRefused,
)
from app.services.instance_template_service import InstanceTemplateService
from app.schemas.instance_template import (
    InstanceTemplateResponse,
    InstanceFromTemplateRequest,
)
from app.schemas.instance import InstanceResponse, InstanceListResponse
from app.services.redirector_service import RedirectorService
from app.utils.provisioning import ProvisioningBusy, is_sponsor, provisioning_open
from app.utils.ssh_keys import public_key_fingerprint

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/participants", tags=["Participant Portal"])


class ProviderStats(BaseModel):
    """Provider instance statistics."""
    provider: str
    current_count: int
    max_instances: int  # 0 = unlimited


class ProviderStatsResponse(BaseModel):
    """Response containing provider statistics."""
    providers: List[ProviderStats]


async def get_instance_service(db: AsyncSession = Depends(get_db)) -> InstanceService:
    """Get InstanceService dependency."""
    return InstanceService(db)


async def get_template_service(db: AsyncSession = Depends(get_db)) -> InstanceTemplateService:
    """Get InstanceTemplateService dependency."""
    return InstanceTemplateService(db)


@router.get("/available-templates", response_model=list[InstanceTemplateResponse])
async def list_available_templates(
    current_user: User = Depends(require_permission("instances.view")),
    db: AsyncSession = Depends(get_db),
    service: InstanceTemplateService = Depends(get_template_service),
):
    """List instance templates available for participant provisioning.

    Empty unless there is an active event and provisioning is open for this user:
    the event's vpn_available is on, or the event is in test mode and the user is
    a sponsor (the same rule as VPN requests). Only active templates are listed,
    each with its max_instances and current_instance_count.
    """
    # Get active event
    result = await db.execute(
        select(Event).where(Event.is_active == True)
    )
    active_event = result.scalar_one_or_none()

    if not active_event:
        return []

    if not provisioning_open(current_user, active_event):
        return []

    # List templates for active event
    templates, _ = await service.list_templates(
        event_id=active_event.id,
        is_active=True,
        page=1,
        page_size=100,
    )

    counts = await service.get_instance_counts([t.id for t in templates])

    # Build responses with computed fields
    items = []
    for template in templates:
        item_dict = InstanceTemplateResponse.model_validate(template).model_dump()
        item_dict["current_instance_count"] = counts.get(template.id, 0)

        if template.cloud_init_template:
            item_dict["cloud_init_template_name"] = template.cloud_init_template.name
        if template.license_product:
            item_dict["license_product_name"] = template.license_product.name

        items.append(InstanceTemplateResponse(**item_dict))

    return items


@router.post("/instances", response_model=InstanceResponse, status_code=201)
async def provision_instance(
    data: InstanceFromTemplateRequest,
    request: Request,
    current_user: User = Depends(require_cleared("instances.provision")),
    db: AsyncSession = Depends(get_db),
    instance_service: InstanceService = Depends(get_instance_service),
    template_service: InstanceTemplateService = Depends(get_template_service),
):
    """Provision a new instance from a template (participant self-service).

    Requirements:
    - Minor clearance (require_cleared)
    - The template is assigned to an event, and that event is active (else 400)
    - Provisioning is open: vpn_available, or test mode for sponsors (else 403).
      A test-mode sponsor rehearsal still gets a VPN.
    - Under the template's max_instances and the provider cap (else 409). The
      template cap is checked and the instance created under a per-template lock.
    """
    # Get template
    template = await template_service.get_template(data.template_id)
    if not template:
        raise not_found("Template", data.template_id)

    event = template.event
    if event is None:
        raise bad_request("Template is not assigned to an event")

    # Verify event is active
    if not event.is_active:
        raise bad_request("Event is not active")

    if not provisioning_open(current_user, event):
        raise forbidden(f"Instance provisioning is not available yet for {event.name}")
    rehearsal = bool(not event.vpn_available and event.test_mode and is_sponsor(current_user))

    # Check caps and create (under the template lock)
    try:
        instance = await instance_service.provision_from_template(
            template_id=data.template_id,
            name=data.name,
            assigned_to_user_id=current_user.id,
            created_by_user_id=current_user.id,
            visibility=data.visibility,
            notes=data.notes,
            test_mode_rehearsal=rehearsal,
        )
    except ProvisioningRefused as e:
        raise conflict(str(e))
    except ProvisioningBusy:
        raise conflict("Another instance is being created from this template. Try again in a moment.")
    except ValueError as e:
        raise bad_request(str(e))
    except Exception as e:
        logger.error("Failed to provision instance: %s", e)
        raise server_error("Failed to provision instance")

    audit = AuditService(db)
    await audit.log_instance_create(
        user_id=current_user.id,
        instance_id=instance.id,
        details={
            "name": instance.name,
            "provider": instance.provider,
            "template_id": data.template_id,
            "source": "participant_self_service",
            **({"test_mode_rehearsal": True} if rehearsal else {}),
        },
        ip_address=request.client.host if request.client else None,
    )

    return InstanceResponse.model_validate(instance)


def _event_key_access(instance: Instance) -> Optional[bool]:
    """Whether the event's SSH key (the one participants download) logs in (#168).

    The instance saved the fingerprint of the key cloud-init put on it. It
    differs from the event key's when the template has its own key, or when
    the event key was replaced since. None for instances without a fingerprint.
    """
    if not instance.ssh_key_fingerprint:
        return None
    event = instance.event
    event_fp = public_key_fingerprint(event.ssh_public_key) if event else None
    return event_fp == instance.ssh_key_fingerprint


@router.get("/instances", response_model=InstanceListResponse)
async def list_my_instances(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    status: Optional[str] = Query(None),
    current_user: User = Depends(require_permission("instances.view")),
    service: InstanceService = Depends(get_instance_service),
):
    """List instances visible to the current participant.

    Shows:
    - Private instances created by the user
    - Shared/public instances from other participants
    """
    # Get user's private instances
    my_instances, my_total = await service.list_tracked_instances(
        page=1,
        page_size=1000,  # Get all for filtering
        created_by_user_id=current_user.id,
        status=status,
    )

    # Get shared/public instances from others
    result = await service.session.execute(
        select(Instance)
        .options(
            selectinload(Instance.event),
            selectinload(Instance.created_by),
            selectinload(Instance.instance_template)
        )
        .where(
            and_(
                Instance.deleted_at.is_(None),
                Instance.created_by_user_id != current_user.id,
                Instance.visibility == "public"
            )
        )
        .order_by(Instance.created_at.desc())
    )
    shared_instances = list(result.scalars().all())

    # Combine and paginate
    all_instances = my_instances + shared_instances
    total = len(all_instances)

    # Apply pagination
    start = (page - 1) * page_size
    end = start + page_size
    instances = all_instances[start:end]

    total_pages = (total + page_size - 1) // page_size

    # Build responses
    items = []
    for instance in instances:
        item_dict = InstanceResponse.model_validate(instance).model_dump()

        if instance.event:
            item_dict["event_name"] = f"{instance.event.year} - {instance.event.name}"
        if instance.created_by:
            item_dict["created_by_username"] = instance.created_by.pandas_username or instance.created_by.email
        if instance.instance_template:
            item_dict["instance_template_name"] = instance.instance_template.name
        item_dict["event_key_access"] = _event_key_access(instance)

        items.append(InstanceResponse(**item_dict))

    return InstanceListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


@router.delete("/instances/{instance_id}")
async def delete_my_instance(
    instance_id: int,
    request: Request,
    current_user: User = Depends(require_permission("instances.delete")),
    service: InstanceService = Depends(get_instance_service),
):
    """Delete an instance.

    Permissions:
    - Can delete own private instances
    - Can delete own shared/public instances (creator only)
    - Cannot delete other users' shared/public instances
    """
    instance = await service.get_tracked_instance(instance_id)

    if not instance:
        raise not_found("Instance", instance_id)

    # Check ownership
    is_creator = instance.created_by_user_id == current_user.id

    if not is_creator:
        raise forbidden("You can only delete instances you created")

    # Block deletion if instance is under redirector management
    redir_svc = RedirectorService(service.session)
    redirector = await redir_svc.get_redirector_by_instance_id(instance_id)
    if redirector:
        raise forbidden(
            "This instance is under redirector management "
            f"('{redirector.name}'). Remove it from redirector management first."
        )

    instance_name = instance.name
    instance_provider = instance.provider

    # Delete. The row is only marked deleted once the provider confirms it.
    try:
        ok = await service.delete_and_track_instance(instance_id)
    except InstanceDeletionError:
        raise HTTPException(
            status_code=502,
            detail=(
                "The cloud provider did not confirm the instance was deleted. "
                "It has been left in place; please try again or contact an admin."
            ),
        )
    if not ok:
        raise server_error("Failed to delete instance")

    audit = AuditService(service.session)
    await audit.log_instance_delete(
        user_id=current_user.id,
        instance_id=instance_id,
        details={
            "name": instance_name,
            "provider": instance_provider,
            "source": "participant_self_service",
        },
        ip_address=request.client.host if request.client else None,
    )

    return {"success": True, "message": "Instance deleted"}


@router.patch("/instances/{instance_id}", response_model=InstanceResponse)
async def update_my_instance(
    instance_id: int,
    request: Request,
    visibility: Optional[str] = Form(None),
    notes: Optional[str] = Form(None),
    current_user: User = Depends(require_permission("instances.view")),
    db: AsyncSession = Depends(get_db),
    service: InstanceService = Depends(get_instance_service),
):
    """Update instance visibility and notes.

    Permissions:
    - Only creator can update their instances
    """
    instance = await service.get_tracked_instance(instance_id)

    if not instance:
        raise not_found("Instance", instance_id)

    # Check ownership
    if instance.created_by_user_id != current_user.id:
        raise forbidden("You can only update instances you created")

    # Validate visibility if provided
    changes = {}
    if visibility is not None:
        if visibility not in ["private", "public"]:
            raise bad_request("Invalid visibility. Must be private or public")
        # Visibility parity: a public instance linked to a managed redirector
        # cannot be demoted to private without first removing the redirector,
        # otherwise other operators' stream configs would silently lose access.
        if instance.visibility == "public" and visibility == "private":
            redir_svc = RedirectorService(db)
            linked = await redir_svc.get_redirector_by_instance_id(instance_id)
            if linked is not None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        f"This instance is managed by redirector '{linked.name}'. "
                        "Delete the redirector management row first before changing "
                        "the instance visibility to private."
                    ),
                )
        changes["visibility"] = {"old": instance.visibility, "new": visibility}
        instance.visibility = visibility

        # Parity: when an instance is promoted to public, any linked redirector
        # must also be public, otherwise collaborators silently lose visibility
        # even though the parent instance is shared.
        if visibility == "public":
            redir_svc = RedirectorService(db)
            linked = await redir_svc.get_redirector_by_instance_id(instance_id)
            if linked is not None and linked.visibility != "public":
                changes["redirector_visibility_auto_promoted"] = {
                    "redirector_id": linked.id,
                    "redirector_name": linked.name,
                    "old": linked.visibility,
                    "new": "public",
                }
                linked.visibility = "public"

    # Update notes if provided
    if notes is not None:
        changes["notes"] = True
        instance.notes = notes

    # Save changes
    await db.commit()
    await db.refresh(instance)

    if changes:
        audit = AuditService(db)
        await audit.log_instance_update(
            user_id=current_user.id,
            instance_id=instance_id,
            changes={**changes, "source": "participant_self_service"},
            ip_address=request.client.host if request.client else None,
        )

    return InstanceResponse.model_validate(instance)


@router.post("/instances/{instance_id}/sync", response_model=InstanceResponse)
async def sync_my_instance(
    instance_id: int,
    current_user: User = Depends(require_permission("instances.sync_status")),
    service: InstanceService = Depends(get_instance_service),
):
    """Sync instance status from cloud provider.

    Permissions:
    - Can sync own instances or public instances
    """
    instance = await service.get_tracked_instance(instance_id)

    if not instance:
        raise not_found("Instance", instance_id)

    # Check if user can access this instance
    is_owner = instance.created_by_user_id == current_user.id
    is_public = instance.visibility == "public"

    if not (is_owner or is_public):
        raise forbidden("You can only sync your own instances or public instances")

    # Sync status
    synced_instance = await service.sync_instance_status(instance_id)
    if not synced_instance:
        raise server_error("Failed to sync instance status")

    return InstanceResponse.model_validate(synced_instance)


@router.get("/provider-stats", response_model=ProviderStatsResponse)
async def get_provider_stats(
    current_user: User = Depends(require_permission("instances.view")),
    template_service: InstanceTemplateService = Depends(get_template_service),
):
    """Get provider instance limits and current usage.

    Shows current instance counts and maximum allowed for each provider.
    Helps participants understand capacity constraints.
    """
    # Get unique providers from instance templates
    providers = ["openstack", "digitalocean"]  # Known providers

    stats = []
    for provider in providers:
        current_count = await template_service.get_provider_instance_count(provider)
        max_instances = await template_service.get_provider_max_instances(provider)

        stats.append(ProviderStats(
            provider=provider,
            current_count=current_count,
            max_instances=max_instances
        ))

    return ProviderStatsResponse(providers=stats)
