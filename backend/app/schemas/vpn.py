"""Pydantic schemas for VPN management."""
from datetime import datetime
from typing import Optional, List
from pydantic import BaseModel, Field


class VPNCredentialBase(BaseModel):
    """Base VPN credential schema."""

    endpoint: str = Field(..., description="VPN server endpoint (ip:port)")


class VPNCredentialResponse(BaseModel):
    """VPN credential response schema."""

    id: int
    interface_ip: str
    ipv4_address: Optional[str]
    endpoint: str
    assignment_type: str = "USER_REQUESTABLE"
    file_hash: Optional[str] = None
    request_batch_id: Optional[str] = None
    is_available: bool
    assigned_to_user_id: Optional[int]
    assigned_at: Optional[datetime]
    created_at: datetime
    # Event pool the credential belongs to; None = unscoped (never assigned)
    event_id: Optional[int] = None

    # Assigned user info (if assigned to user)
    assigned_to_email: Optional[str] = None
    assigned_to_name: Optional[str] = None

    # Assigned instance info (if assigned to instance)
    assigned_to_instance_id: Optional[int] = None
    assigned_instance_at: Optional[datetime] = None
    assigned_instance_name: Optional[str] = None
    assigned_instance_created_by_email: Optional[str] = None
    assigned_instance_created_by_name: Optional[str] = None

    model_config = {
        "from_attributes": True
    }


class VPNCredentialListResponse(BaseModel):
    """Response for VPN credential list with pagination."""

    items: List[VPNCredentialResponse]
    total: int
    page: int
    page_size: int
    total_pages: int


class VPNStats(BaseModel):
    """VPN statistics for admin dashboard."""

    total_credentials: int
    available_count: int
    assigned_count: int
    # Credentials with no event (global, whatever the event filter): never
    # assigned until an admin attributes them to an event (#46)
    unscoped_count: int = 0


class VPNAttributeUnscopedRequest(BaseModel):
    """Attribute unscoped credentials to an event (#46).

    Give ``vpn_ids`` to attribute exactly those rows, or ``expected_count``
    (the unscoped count the admin saw) to attribute every unscoped row.
    """

    event_id: int
    vpn_ids: Optional[List[int]] = Field(default=None, max_length=10000)
    expected_count: Optional[int] = Field(default=None, ge=0)


class VPNAttributeUnscopedResponse(BaseModel):
    """Result of attributing unscoped credentials to an event."""

    success: bool
    message: str
    event_id: int
    attributed_count: int


class VPNAssignRequest(BaseModel):
    """Request to assign VPN to a participant."""

    participant_id: int
    count: int = Field(default=1, ge=1, le=25, description="Number of VPNs to assign (max 25)")


class VPNAssignResponse(BaseModel):
    """Response for VPN assignment."""

    success: bool
    message: str
    assigned_count: int = 0
    participant_id: Optional[int] = None


class VPNConfigResponse(BaseModel):
    """WireGuard configuration file content."""

    config: str
    filename: str


class VPNBulkAssignRequest(BaseModel):
    """Request to bulk assign VPN to multiple participants."""

    participant_ids: List[int]
    count_per_participant: int = Field(default=1, ge=1, le=25, description="VPNs per participant (max 25)")


class VPNBulkAssignResponse(BaseModel):
    """Response for bulk VPN assignment."""

    success: bool
    message: str
    assigned_count: int
    failed_ids: List[int] = []
    errors: List[str] = []


class VPNRequestRequest(BaseModel):
    """Request for participant to request VPN credentials."""

    count: int = Field(default=1, ge=1, le=25, description="Number of VPNs to request (max 25)")


class VPNRequestResponse(BaseModel):
    """Response for participant VPN request."""

    success: bool
    message: str
    assigned_count: int
    total_vpns: int  # Total VPNs user now has


class VPNImportResponse(BaseModel):
    """Response from queueing a VPN bulk import job.

    The actual import runs asynchronously in a background task. Clients
    should poll ``GET /api/vpn/import-jobs/{job_id}`` for progress and the
    final imported/skipped counts.
    """

    success: bool
    message: str
    job_id: int
    status: str


class VPNImportJobResponse(BaseModel):
    """Detailed status of a VPN import job."""

    id: int
    status: str  # pending | processing | completed | failed
    filename: Optional[str] = None
    file_size_bytes: int
    assignment_type: str
    endpoint_override: Optional[str] = None
    event_id: Optional[int] = None

    total_files: Optional[int] = None
    processed_files: int
    imported_count: int
    skipped_count: int
    error_count: int
    errors: List[str] = []

    created_at: datetime
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    last_error: Optional[str] = None
    created_by_user_id: Optional[int] = None


class VPNImportJobListResponse(BaseModel):
    """List of recent VPN import jobs."""

    items: List[VPNImportJobResponse]
    total: int


class VPNMyCredentialsResponse(BaseModel):
    """Response for participant's own VPN credentials."""

    credentials: List[VPNCredentialResponse]
    total: int


class VPNBulkDeleteRequest(BaseModel):
    """Request to bulk delete VPN credentials."""

    vpn_ids: List[int] = Field(..., description="List of VPN credential IDs to delete")


DELETE_ALL_CONFIRM_PHRASE = "DELETE ALL VPN CREDENTIALS"


class VPNDeleteAllRequest(BaseModel):
    """Delete-all needs the phrase typed out (#46)."""

    confirm: str = Field(..., description=f'Must be exactly "{DELETE_ALL_CONFIRM_PHRASE}"')


class VPNDeleteByEventRequest(BaseModel):
    """Delete one event's whole VPN pool. expected_count must match the pool now."""

    event_id: int
    expected_count: int = Field(..., ge=0)


class VPNDeleteUnscopedRequest(BaseModel):
    """Delete every unscoped row. expected_count must match the unscoped count now."""

    expected_count: int = Field(..., ge=0)


class VPNBulkDeleteResponse(BaseModel):
    """Response from queueing a bulk VPN deletion job.

    The actual deletion runs asynchronously in a background task. Clients
    should poll ``GET /api/vpn/delete-jobs/{job_id}`` for progress and the
    final deleted count.
    """

    success: bool
    message: str
    job_id: int
    status: str


class VPNDeleteJobResponse(BaseModel):
    """Detailed status of a VPN bulk-delete job."""

    id: int
    status: str  # pending | processing | completed | failed
    mode: str  # by_ids | all | by_event | unscoped
    event_id: Optional[int] = None  # by_event only
    total_credentials: Optional[int] = None
    processed_credentials: int
    deleted_count: int
    failed_count: int
    errors: List[str] = []

    created_at: datetime
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    last_error: Optional[str] = None
    created_by_user_id: Optional[int] = None


class VPNDeleteJobListResponse(BaseModel):
    """List of recent VPN bulk-delete jobs."""

    items: List[VPNDeleteJobResponse]
    total: int


class VPNRequestBatch(BaseModel):
    """VPN request batch information."""

    batch_id: str
    requested_at: datetime
    count: int


class VPNRequestBatchesResponse(BaseModel):
    """Response for user's VPN request batches."""

    batches: List[VPNRequestBatch]
    total_batches: int


class VPNUpdateAssignmentTypeRequest(BaseModel):
    """Request to update VPN assignment type."""

    assignment_type: str = Field(..., description="USER_REQUESTABLE | INSTANCE_AUTO_ASSIGN | RESERVED")


class VPNUpdateAssignmentTypeResponse(BaseModel):
    """Response for VPN assignment type update."""

    success: bool
    message: str
    vpn_id: int
    new_assignment_type: str


class VPNBulkUpdateAssignmentTypeRequest(BaseModel):
    """Request to bulk update VPN assignment types."""

    vpn_ids: List[int] = Field(..., description="List of VPN credential IDs")
    assignment_type: str = Field(..., description="USER_REQUESTABLE | INSTANCE_AUTO_ASSIGN | RESERVED")


class VPNBulkUpdateAssignmentTypeResponse(BaseModel):
    """Response for bulk VPN assignment type update."""

    success: bool
    message: str
    success_count: int
    skipped_count: int
    errors: List[str] = []


class VPNInstancePoolStats(BaseModel):
    """Statistics for INSTANCE_AUTO_ASSIGN VPN pool."""

    total: int = Field(..., description="Total INSTANCE_AUTO_ASSIGN VPNs")
    available: int = Field(..., description="Available INSTANCE_AUTO_ASSIGN VPNs")
    assigned: int = Field(..., description="Assigned INSTANCE_AUTO_ASSIGN VPNs")
    unscoped_count: int = Field(0, description="Credentials of any type with no event (global)")
