"""Instance Template Pydantic schemas."""
from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field


class InstanceTemplateCreate(BaseModel):
    """Schema for creating instance templates."""
    name: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None
    provider: str = Field(default="openstack")

    # OpenStack fields
    flavor_id: Optional[str] = None
    network_id: Optional[str] = None

    # DigitalOcean fields
    provider_size_slug: Optional[str] = None
    provider_region: Optional[str] = None

    # Common
    image_id: str
    cloud_init_template_id: Optional[int] = None
    license_product_id: Optional[int] = None
    event_id: Optional[int] = None
    is_redirector: bool = False
    ssh_username: str = Field(default="root", max_length=50)
    # Max live instances from this template; None or 0 = no template limit
    max_instances: Optional[int] = Field(None, ge=0)


class InstanceTemplateUpdate(BaseModel):
    """Schema for updating instance templates."""
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = None
    is_active: Optional[bool] = None
    is_redirector: Optional[bool] = None
    ssh_username: Optional[str] = Field(None, max_length=50)
    # event_id: None detaches; int assigns (must be a non-archived event)
    event_id: Optional[int] = None
    # None (sent explicitly) or 0 clears the template limit
    max_instances: Optional[int] = Field(None, ge=0)


class InstanceTemplateResponse(BaseModel):
    """Schema for instance template responses."""
    id: int
    name: str
    description: Optional[str]
    provider: str
    flavor_id: Optional[str]
    network_id: Optional[str]
    provider_size_slug: Optional[str]
    provider_region: Optional[str]
    image_id: str
    cloud_init_template_id: Optional[int]
    cloud_init_template_name: Optional[str] = None  # Computed
    license_product_id: Optional[int]
    license_product_name: Optional[str] = None  # Computed
    event_id: Optional[int] = None
    event_name: Optional[str] = None  # Computed
    created_by_user_id: Optional[int]
    created_by_username: Optional[str] = None  # Computed
    is_active: bool
    is_redirector: bool = False
    ssh_username: str = "root"
    max_instances: Optional[int] = None
    current_instance_count: Optional[int] = None  # Computed: live instances from this template
    # Own SSH key (#147): never the private half
    has_ssh_key: bool = False
    has_ssh_private_key: bool = False
    ssh_key_fingerprint: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class InstanceTemplateListResponse(BaseModel):
    """Schema for paginated template list responses."""
    items: list[InstanceTemplateResponse]
    total: int
    page: int
    page_size: int
    total_pages: int


class InstanceFromTemplateRequest(BaseModel):
    """Schema for provisioning instance from template."""
    template_id: int
    name: str = Field(..., min_length=1, max_length=255)
    visibility: str = Field(default="private", pattern="^(private|public)$")
    notes: Optional[str] = None


class TemplateSSHPublicKeyRequest(BaseModel):
    """Paste a public key (no private half; not allowed on redirector templates)."""
    public_key: str = Field(..., min_length=1, max_length=16384)


class TemplateSSHKeyResponse(BaseModel):
    template_id: int
    has_ssh_key: bool
    has_ssh_private_key: bool
    ssh_key_fingerprint: Optional[str] = None
    ssh_public_key: Optional[str] = None


class TemplateSSHPrivateKeyResponse(BaseModel):
    template_id: int
    template_name: str
    ssh_public_key: Optional[str]
    ssh_private_key: str
