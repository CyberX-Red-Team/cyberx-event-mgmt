"""Instance Template management API routes (Admin-only)."""
import logging
from typing import Optional

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_db, require_permission
from app.api.exceptions import not_found, bad_request, forbidden, server_error
from app.models.user import User
from app.services.instance_template_service import InstanceTemplateService
from app.schemas.instance_template import (
    InstanceTemplateCreate,
    InstanceTemplateUpdate,
    InstanceTemplateResponse,
    InstanceTemplateListResponse,
    TemplateSSHKeyResponse,
    TemplateSSHPrivateKeyResponse,
    TemplateSSHPublicKeyRequest,
)
from app.services.audit_service import AuditService
from app.utils.encryption import decrypt_field, encrypt_field
from app.utils.provisioning import is_admin
from app.utils.ssh_keys import generate_ssh_keypair, parse_public_key

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/admin/instance-templates", tags=["Instance Templates (Admin)"])


async def get_template_service(db: AsyncSession = Depends(get_db)) -> InstanceTemplateService:
    """Get InstanceTemplateService dependency."""
    return InstanceTemplateService(db)


@router.get("", response_model=InstanceTemplateListResponse)
async def list_templates(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    event_id: Optional[int] = Query(None),
    is_active: Optional[bool] = Query(None),
    current_user: User = Depends(require_permission("cloud.manage_templates")),
    service: InstanceTemplateService = Depends(get_template_service),
):
    """List instance templates with filtering and pagination."""
    templates, total = await service.list_templates(
        event_id=event_id,
        is_active=is_active,
        page=page,
        page_size=page_size,
    )

    total_pages = (total + page_size - 1) // page_size
    counts = await service.get_instance_counts([t.id for t in templates])

    # Build responses with computed fields
    items = []
    for template in templates:
        item_dict = InstanceTemplateResponse.model_validate(template).model_dump()
        item_dict["current_instance_count"] = counts.get(template.id, 0)

        # Add computed fields
        if template.event:
            item_dict["event_name"] = f"{template.event.year} - {template.event.name}"
        if template.cloud_init_template:
            item_dict["cloud_init_template_name"] = template.cloud_init_template.name
        if template.license_product:
            item_dict["license_product_name"] = template.license_product.name
        if template.created_by:
            item_dict["created_by_username"] = template.created_by.pandas_username or template.created_by.email

        items.append(InstanceTemplateResponse(**item_dict))

    return InstanceTemplateListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


@router.post("", response_model=InstanceTemplateResponse, status_code=201)
async def create_template(
    data: InstanceTemplateCreate,
    current_user: User = Depends(require_permission("cloud.manage_templates")),
    service: InstanceTemplateService = Depends(get_template_service),
):
    """Create a new instance template."""
    try:
        template = await service.create_template(
            name=data.name,
            description=data.description,
            provider=data.provider,
            flavor_id=data.flavor_id,
            network_id=data.network_id,
            provider_size_slug=data.provider_size_slug,
            provider_region=data.provider_region,
            image_id=data.image_id,
            cloud_init_template_id=data.cloud_init_template_id,
            license_product_id=data.license_product_id,
            event_id=data.event_id,
            created_by_user_id=current_user.id,
            max_instances=data.max_instances,
            is_redirector=data.is_redirector,
            ssh_username=data.ssh_username,
        )
    except ValueError as e:
        raise bad_request(str(e))
    except Exception as e:
        logger.error("Failed to create template: %s", e)
        raise server_error("Failed to create template")

    return InstanceTemplateResponse.model_validate(template)


@router.get("/{template_id}", response_model=InstanceTemplateResponse)
async def get_template(
    template_id: int,
    current_user: User = Depends(require_permission("cloud.manage_templates")),
    service: InstanceTemplateService = Depends(get_template_service),
):
    """Get a specific template."""
    template = await service.get_template(template_id)
    if not template:
        raise not_found("Template", template_id)

    response = InstanceTemplateResponse.model_validate(template)
    response.current_instance_count = await service.get_instance_count(template_id)
    return response


@router.patch("/{template_id}", response_model=InstanceTemplateResponse)
async def update_template(
    template_id: int,
    data: InstanceTemplateUpdate,
    current_user: User = Depends(require_permission("cloud.manage_templates")),
    service: InstanceTemplateService = Depends(get_template_service),
):
    """Update a template."""
    try:
        template = await service.update_template(
            template_id,
            **data.model_dump(exclude_unset=True)
        )
        if not template:
            raise not_found("Template", template_id)
    except ValueError as e:
        raise bad_request(str(e))

    return InstanceTemplateResponse.model_validate(template)


@router.delete("/{template_id}")
async def delete_template(
    template_id: int,
    current_user: User = Depends(require_permission("cloud.manage_templates")),
    service: InstanceTemplateService = Depends(get_template_service),
):
    """Delete a template."""
    ok = await service.delete_template(template_id)
    if not ok:
        raise not_found("Template", template_id)

    return {"success": True, "message": "Template deleted"}


# ─── Per-template SSH key (#147) ─────────────────────────────────────
# With a key, new instances from the template get it instead of the event
# key, so participants (who can download the event key) can't log in.
# Changing the key affects new instances only.

async def _template_or_404(service: InstanceTemplateService, template_id: int):
    template = await service.get_template(template_id)
    if not template:
        raise not_found("Template", template_id)
    return template


def _key_response(template) -> TemplateSSHKeyResponse:
    return TemplateSSHKeyResponse(
        template_id=template.id,
        has_ssh_key=template.has_ssh_key,
        has_ssh_private_key=template.has_ssh_private_key,
        ssh_key_fingerprint=template.ssh_key_fingerprint,
        ssh_public_key=template.ssh_public_key,
    )


async def _audit_key(db, request: Request, user: User, action: str, template, **extra):
    await AuditService(db).log(
        action=action,
        user_id=user.id,
        resource_type="INSTANCE_TEMPLATE",
        resource_id=template.id,
        details={"template_name": template.name,
                 "fingerprint": template.ssh_key_fingerprint, **extra},
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )


@router.get("/{template_id}/ssh-key", response_model=TemplateSSHKeyResponse)
async def get_template_ssh_key(
    template_id: int,
    current_user: User = Depends(require_permission("cloud.manage_templates")),
    service: InstanceTemplateService = Depends(get_template_service),
):
    """Whether the template has its own key, its fingerprint and public key."""
    return _key_response(await _template_or_404(service, template_id))


@router.post("/{template_id}/ssh-key/generate", response_model=TemplateSSHKeyResponse)
async def generate_template_ssh_key(
    template_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("cloud.manage_templates")),
    service: InstanceTemplateService = Depends(get_template_service),
):
    """Generate (or replace) the template's key pair."""
    template = await _template_or_404(service, template_id)
    replaced = template.ssh_key_fingerprint
    public_key, private_key = generate_ssh_keypair(comment=f"cyberx-template-{template.id}")
    template.ssh_public_key = public_key
    template.ssh_private_key = encrypt_field(private_key)
    await db.commit()
    await db.refresh(template)
    await _audit_key(db, request, current_user, "TEMPLATE_SSH_KEY_GENERATE", template,
                     **({"replaced_fingerprint": replaced} if replaced else {}))
    return _key_response(template)


@router.put("/{template_id}/ssh-key", response_model=TemplateSSHKeyResponse)
async def set_template_ssh_public_key(
    template_id: int,
    data: TemplateSSHPublicKeyRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("cloud.manage_templates")),
    service: InstanceTemplateService = Depends(get_template_service),
):
    """Use a pasted public key; the private half stays with whoever made it.

    Not for redirector templates: the portal needs the private key to manage them.
    """
    template = await _template_or_404(service, template_id)
    if template.is_redirector:
        raise bad_request(
            "Redirector templates need a generated key pair so the portal can manage "
            "the redirectors. Use Generate instead."
        )
    try:
        public_key = parse_public_key(data.public_key)
    except ValueError as e:
        raise bad_request(str(e))
    replaced = template.ssh_key_fingerprint
    template.ssh_public_key = public_key
    template.ssh_private_key = None
    await db.commit()
    await db.refresh(template)
    await _audit_key(db, request, current_user, "TEMPLATE_SSH_KEY_SET", template,
                     **({"replaced_fingerprint": replaced} if replaced else {}))
    return _key_response(template)


@router.delete("/{template_id}/ssh-key", response_model=TemplateSSHKeyResponse)
async def remove_template_ssh_key(
    template_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("cloud.manage_templates")),
    service: InstanceTemplateService = Depends(get_template_service),
):
    """Remove the key: new instances fall back to the event key."""
    template = await _template_or_404(service, template_id)
    if not template.has_ssh_key:
        return _key_response(template)
    removed = template.ssh_key_fingerprint
    template.ssh_public_key = None
    template.ssh_private_key = None
    await db.commit()
    await db.refresh(template)
    await _audit_key(db, request, current_user, "TEMPLATE_SSH_KEY_REMOVE", template,
                     removed_fingerprint=removed)
    return _key_response(template)


@router.get("/{template_id}/ssh-key/private", response_model=TemplateSSHPrivateKeyResponse)
async def download_template_ssh_private_key(
    template_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("cloud.manage_templates")),
    service: InstanceTemplateService = Depends(get_template_service),
):
    """Admin-only download of the template's private key (audited)."""
    if not is_admin(current_user):
        raise forbidden("Only admins can download a template's private key")
    template = await _template_or_404(service, template_id)
    if not template.ssh_private_key:
        raise not_found("Template private key", template_id)
    await _audit_key(db, request, current_user, "TEMPLATE_SSH_KEY_DOWNLOAD", template)
    return TemplateSSHPrivateKeyResponse(
        template_id=template.id,
        template_name=template.name,
        ssh_public_key=template.ssh_public_key,
        ssh_private_key=decrypt_field(template.ssh_private_key),
    )
