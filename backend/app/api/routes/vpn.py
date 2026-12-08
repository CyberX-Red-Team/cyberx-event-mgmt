"""VPN management API routes."""
from datetime import datetime, timedelta, timezone
from typing import Optional
from fastapi import APIRouter, Depends, Query, UploadFile, File, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func

from app.api.utils.clearance import require_cleared
from app.dependencies import (
    get_db,
    get_current_active_user,
    require_permission,
    permissions
)
from app.api.exceptions import not_found, forbidden, bad_request, conflict, server_error, rate_limited
from app.api.utils.request import extract_client_metadata
from app.api.utils.dependencies import (
    get_vpn_service,
    get_participant_service
)
from app.models.user import User
from app.utils.provisioning import provisioning_open
from app.models.vpn import VPNCredential
from app.models.event import Event
from app.models.app_setting import AppSetting
from app.models.audit_log import AuditLog
from app.models.instance import Instance
from app.services.vpn_service import VPNService, VPNEventError
from app.services.event_service import EventService
from app.services.audit_service import AuditService
from app.services.vpn_import_service import VPNImportService
from app.services.vpn_delete_service import DeleteCountMismatch, VPNDeleteService
from app.services.participant_service import ParticipantService
from app.models.vpn_import_job import VPNImportJob
from app.models.vpn_delete_job import VPNDeleteJob
from app.schemas.vpn import (
    VPNCredentialResponse,
    VPNCredentialListResponse,
    VPNStats,
    VPNAssignRequest,
    VPNAssignResponse,
    VPNConfigResponse,
    VPNBulkAssignRequest,
    VPNBulkAssignResponse,
    VPNRequestRequest,
    VPNRequestResponse,
    VPNImportResponse,
    VPNImportJobResponse,
    VPNImportJobListResponse,
    VPNMyCredentialsResponse,
    VPNBulkDeleteRequest,
    VPNBulkDeleteResponse,
    VPNDeleteAllRequest,
    VPNDeleteByEventRequest,
    VPNDeleteUnscopedRequest,
    DELETE_ALL_CONFIRM_PHRASE,
    VPNDeleteJobResponse,
    VPNDeleteJobListResponse,
    VPNRequestBatchesResponse,
    VPNUpdateAssignmentTypeRequest,
    VPNUpdateAssignmentTypeResponse,
    VPNBulkUpdateAssignmentTypeRequest,
    VPNBulkUpdateAssignmentTypeResponse,
    VPNInstancePoolStats,
    VPNAttributeUnscopedRequest,
    VPNAttributeUnscopedResponse,
)
from app.config import get_settings


settings = get_settings()
router = APIRouter(prefix="/api/vpn", tags=["VPN Management"])

# Rate limiting storage (in production, use Redis)
_rate_limit_cache: dict = {}

NO_ACTIVE_EVENT_POOL = "No active event; VPN pools are per event"


async def _require_active_event(db: AsyncSession) -> Event:
    """The active event, whose pool admin assignment draws from (#46); 409 if none."""
    event = await EventService(db).get_active_event()
    if event is None:
        raise conflict(NO_ACTIVE_EVENT_POOL)
    return event


async def build_vpn_response(
    vpn: VPNCredential,
    db: AsyncSession
) -> VPNCredentialResponse:
    """Build VPN credential response with user and instance info."""
    assigned_email = None
    assigned_name = None
    assigned_instance_id = None
    assigned_instance_name = None
    assigned_instance_created_by_email = None
    assigned_instance_created_by_name = None

    # Fetch user info if assigned to user (fall back to snapshot fields for deleted users)
    if vpn.assigned_to_user_id:
        result = await db.execute(
            select(User).where(User.id == vpn.assigned_to_user_id)
        )
        user = result.scalar_one_or_none()
        if user:
            assigned_email = user.email
            assigned_name = f"{user.first_name} {user.last_name}"
    if not assigned_email and vpn.assigned_to_email:
        assigned_email = vpn.assigned_to_email
        assigned_name = vpn.assigned_to_name

    # Fetch instance info if assigned to instance
    if vpn.assigned_to_instance_id:
        result = await db.execute(
            select(Instance).where(Instance.id == vpn.assigned_to_instance_id)
        )
        instance = result.scalar_one_or_none()
        if instance:
            assigned_instance_id = instance.id
            assigned_instance_name = instance.name

            # Fetch the user who created the instance
            if instance.created_by_user_id:
                user_result = await db.execute(
                    select(User).where(User.id == instance.created_by_user_id)
                )
                creator = user_result.scalar_one_or_none()
                if creator:
                    assigned_instance_created_by_email = creator.email
                    assigned_instance_created_by_name = f"{creator.first_name} {creator.last_name}"

    return VPNCredentialResponse(
        id=vpn.id,
        interface_ip=vpn.interface_ip,
        ipv4_address=vpn.ipv4_address,
        endpoint=vpn.endpoint,
        assignment_type=vpn.assignment_type,
        file_hash=vpn.file_hash,
        request_batch_id=vpn.request_batch_id,
        is_available=vpn.is_available,
        event_id=vpn.event_id,
        assigned_to_user_id=vpn.assigned_to_user_id,
        assigned_at=vpn.assigned_at,
        created_at=vpn.created_at,
        assigned_to_email=assigned_email,
        assigned_to_name=assigned_name,
        assigned_to_instance_id=assigned_instance_id,
        assigned_instance_at=vpn.assigned_instance_at,
        assigned_instance_name=assigned_instance_name,
        assigned_instance_created_by_email=assigned_instance_created_by_email,
        assigned_instance_created_by_name=assigned_instance_created_by_name
    )


def check_rate_limit(user_id: int, window_minutes: int = 5, max_requests: int = 3) -> bool:
    """
    Check if user has exceeded rate limit for VPN requests.

    Returns True if rate limit exceeded, False if OK to proceed.
    """
    now = datetime.now(timezone.utc)
    cache_key = f"vpn_request_{user_id}"

    if cache_key not in _rate_limit_cache:
        _rate_limit_cache[cache_key] = []

    # Clean old entries
    window_start = now - timedelta(minutes=window_minutes)
    _rate_limit_cache[cache_key] = [
        ts for ts in _rate_limit_cache[cache_key] if ts > window_start
    ]

    # Check limit
    if len(_rate_limit_cache[cache_key]) >= max_requests:
        return True

    # Record this request
    _rate_limit_cache[cache_key].append(now)
    return False


async def create_vpn_audit_log(
    db: AsyncSession,
    user_id: int,
    action: str,
    details: dict,
    request: Optional[Request] = None
) -> None:
    """
    Create an audit log entry for VPN-related actions.

    Args:
        db: Database session
        user_id: User performing the action
        action: Action name (e.g., VPN_REQUEST, VPN_REQUEST_RATE_LIMITED, VPN_REQUEST_FAILED)
        details: Additional details to log (JSON-serializable dict)
        request: Optional FastAPI request object for IP and user agent
    """
    ip_address, user_agent = extract_client_metadata(request)
    audit_log = AuditLog(
        user_id=user_id,
        action=action,
        resource_type="VPN",
        details=details,
        ip_address=ip_address,
        user_agent=user_agent
    )
    db.add(audit_log)
    await db.commit()


# ============== Admin/Sponsor Endpoints ==============

@router.get("/credentials", response_model=VPNCredentialListResponse)
async def list_vpn_credentials(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=100, description="Items per page"),
    is_available: Optional[bool] = Query(None, description="Filter by availability"),
    assignment_type: Optional[str] = Query(None, description="Filter by assignment type"),
    search: Optional[str] = Query(None, description="Search by IP or username"),
    sort_by: str = Query("id", description="Sort field"),
    sort_order: str = Query("asc", description="Sort order: asc or desc"),
    group_by: Optional[str] = Query(None, description="Group by column (disables pagination)"),
    event_id: Optional[int] = Query(None, description="Only this event's pool"),
    unscoped: bool = Query(False, description="Only credentials with no event (overrides event_id)"),
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    service: VPNService = Depends(get_vpn_service),
    db: AsyncSession = Depends(get_db)
):
    """List all VPN credentials (admin/sponsor only)."""
    credentials, total = await service.list_credentials(
        event_id=event_id,
        unscoped=unscoped,
        page=page,
        page_size=page_size,
        is_available=is_available,
        assignment_type=assignment_type,
        search=search,
        sort_by=sort_by,
        sort_order=sort_order,
        group_by=group_by,
    )

    items = []
    for vpn in credentials:
        item = await build_vpn_response(vpn, db)
        items.append(item)

    if group_by:
        return VPNCredentialListResponse(
            items=items,
            total=total,
            page=1,
            page_size=total or 1,
            total_pages=1
        )

    total_pages = (total + page_size - 1) // page_size

    return VPNCredentialListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages
    )


@router.get("/stats", response_model=VPNStats)
async def get_vpn_stats(
    event_id: Optional[int] = Query(None, description="Only this event's pool (default: all)"),
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    service: VPNService = Depends(get_vpn_service)
):
    """Get VPN statistics (admin/sponsor only). ``unscoped_count`` is always global."""
    stats = await service.get_statistics(event_id=event_id)
    return VPNStats(**stats)


@router.post("/attribute-unscoped", response_model=VPNAttributeUnscopedResponse)
async def attribute_unscoped_credentials(
    data: VPNAttributeUnscopedRequest,
    request: Request,
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    db: AsyncSession = Depends(get_db),
):
    """
    Attribute unscoped VPN credentials (no event) to an event (#46).

    Unscoped rows were imported before pools were per event, and are never
    assigned. With ``vpn_ids``, exactly those rows (all must be unscoped, else
    409). Without them, ``expected_count`` must equal the current unscoped
    count (409 otherwise), and every unscoped row is attributed. The event
    must exist and not be archived (archived: delete the rows instead).
    """
    service = VPNService(db)
    try:
        ids = await service.attribute_unscoped(
            data.event_id,
            vpn_ids=data.vpn_ids,
            expected_count=data.expected_count,
        )
    except VPNEventError as e:
        await db.rollback()
        if e.status_code == 404:
            raise not_found("Event", data.event_id)
        if e.status_code == 400:
            raise bad_request(str(e))
        raise conflict(str(e))

    ip_address, user_agent = extract_client_metadata(request)
    await AuditService(db).log(
        action="VPN_ATTRIBUTE_UNSCOPED",
        user_id=current_user.id,
        resource_type="VPN",
        details={
            "event_id": data.event_id,
            "count": len(ids),
            "vpn_ids": ids[:100],
        },
        ip_address=ip_address,
        user_agent=user_agent,
    )
    await db.commit()

    return VPNAttributeUnscopedResponse(
        success=True,
        message=f"Attributed {len(ids)} VPN credential(s) to event {data.event_id}",
        event_id=data.event_id,
        attributed_count=len(ids),
    )


@router.post("/assign", response_model=VPNAssignResponse)
async def assign_vpn(
    data: VPNAssignRequest,
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    vpn_service: VPNService = Depends(get_vpn_service),
    participant_service: ParticipantService = Depends(get_participant_service)
):
    """Assign VPN(s) to a participant (admin/sponsor only)."""
    # Verify participant exists
    participant = await participant_service.get_participant(data.participant_id)
    if not participant:
        raise not_found("Participant not found")

    # Check permission to assign VPN to this participant
    permissions.can_assign_vpn_to_participant(current_user, participant)

    # A participant under 18 gets access only with valid guardian consent
    from app.api.utils.clearance import ensure_cleared
    await ensure_cleared(vpn_service.session, participant)

    # Pools are per event (#46): draw from the active event's pool.
    # vpn_available stays unchecked for admins.
    active_event = await _require_active_event(vpn_service.session)

    # Assign requested number of VPNs
    count, message, vpns = await vpn_service.request_vpns(
        user_id=data.participant_id,
        count=data.count,
        username=participant.pandas_username,
        event_id=active_event.id,
    )

    return VPNAssignResponse(
        success=count > 0,
        message=message,
        assigned_count=count,
        participant_id=data.participant_id
    )


@router.post("/bulk-assign", response_model=VPNBulkAssignResponse)
async def bulk_assign_vpn(
    data: VPNBulkAssignRequest,
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    vpn_service: VPNService = Depends(get_vpn_service),
    participant_service: ParticipantService = Depends(get_participant_service)
):
    """Bulk assign VPN to multiple participants (admin only).

    Draws from the active event's pool (#46); 409 if there's no active event.
    """
    from app.services.minor_service import participant_is_cleared

    total_assigned = 0
    failed_ids = []
    errors = []

    # Loaded once: the pool to draw from, and the event for the minor check
    active_event = await _require_active_event(vpn_service.session)
    active_event_id = active_event.id

    for participant_id in data.participant_ids:
        participant = await participant_service.get_participant(participant_id)
        if not participant:
            failed_ids.append(participant_id)
            errors.append(f"Participant {participant_id} not found")
            continue

        # Skip (and report) participants under 18 without valid guardian consent
        if not await participant_is_cleared(
            vpn_service.session, participant, active_event,
        ):
            failed_ids.append(participant_id)
            errors.append(f"Participant {participant_id}: awaiting guardian consent")
            continue

        count, message, _ = await vpn_service.request_vpns(
            user_id=participant_id,
            count=data.count_per_participant,
            username=participant.pandas_username,
            event_id=active_event_id,
        )

        if count > 0:
            total_assigned += count
        else:
            failed_ids.append(participant_id)
            errors.append(f"Participant {participant_id}: {message}")

    return VPNBulkAssignResponse(
        success=total_assigned > 0,
        message=f"Assigned {total_assigned} VPN credentials",
        assigned_count=total_assigned,
        failed_ids=failed_ids,
        errors=errors
    )


def _serialize_import_job(job: VPNImportJob) -> VPNImportJobResponse:
    """Convert a VPNImportJob ORM row to its response schema."""
    error_items: list[str] = []
    if job.errors and isinstance(job.errors, dict):
        items = job.errors.get("items")
        if isinstance(items, list):
            error_items = [str(x) for x in items]
    return VPNImportJobResponse(
        id=job.id,
        status=job.status,
        filename=job.filename,
        file_size_bytes=job.file_size_bytes,
        assignment_type=job.assignment_type,
        endpoint_override=job.endpoint_override,
        event_id=job.event_id,
        total_files=job.total_files,
        processed_files=job.processed_files,
        imported_count=job.imported_count,
        skipped_count=job.skipped_count,
        error_count=job.error_count,
        errors=error_items,
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        last_error=job.last_error,
        created_by_user_id=job.created_by_user_id,
    )


@router.post("/import", response_model=VPNImportResponse)
async def import_vpn_configs(
    file: UploadFile = File(..., description="ZIP file containing WireGuard .conf files"),
    endpoint: Optional[str] = Query(None, description="Optional VPN server endpoint override (ip:port)"),
    assignment_type: str = Query("USER_REQUESTABLE", description="Assignment type: USER_REQUESTABLE | INSTANCE_AUTO_ASSIGN | RESERVED"),
    event_id: Optional[int] = Query(None, description="Event whose pool these configs join (default: the active event)"),
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    db: AsyncSession = Depends(get_db),
):
    """
    Queue a VPN credential import from a ZIP file (admin only).

    The upload is staged to R2 and a background job is created. The actual
    import runs in a scheduled task and progress can be polled via
    ``GET /api/vpn/import-jobs/{job_id}``. This endpoint returns immediately
    once the upload is staged.

    The ZIP file should contain WireGuard ``.conf`` files with ``[Interface]``,
    ``[Peer]``, and ``Endpoint`` sections. The endpoint will be parsed from
    each config file unless an override is provided.

    Assignment types:
    - USER_REQUESTABLE: VPNs available for participant self-service requests (default)
    - INSTANCE_AUTO_ASSIGN: VPNs automatically assigned to instances in events with vpn_available=true
    - RESERVED: VPNs held in reserve, not available for auto-assignment

    Every imported credential joins one event's pool (#46): ``event_id``, or
    the active event when omitted. Inactive events are allowed (the next
    event is prepared while inactive); archived events are not.
    """
    valid_types = ["USER_REQUESTABLE", "INSTANCE_AUTO_ASSIGN", "RESERVED"]
    if assignment_type not in valid_types:
        raise bad_request(
            f"Invalid assignment_type. Must be one of: {', '.join(valid_types)}"
        )

    if not file.filename or not file.filename.endswith(".zip"):
        raise bad_request("File must be a ZIP archive")

    event_service = EventService(db)
    if event_id is None:
        target_event = await event_service.get_active_event()
        if target_event is None:
            raise bad_request("Choose the event these VPN configs are for")
    else:
        target_event = await event_service.get_event(event_id)
        if target_event is None:
            raise not_found("Event", event_id)
        if target_event.is_archived:
            raise bad_request("Can't import VPN configs into an archived event")
    target_event_id = target_event.id

    content = await file.read()

    max_bytes = settings.VPN_IMPORT_MAX_FILE_SIZE_MB * 1024 * 1024
    if len(content) > max_bytes:
        raise bad_request(
            f"File too large (max {settings.VPN_IMPORT_MAX_FILE_SIZE_MB}MB)"
        )

    import_service = VPNImportService(db)
    try:
        job = await import_service.stage_upload(
            zip_bytes=content,
            filename=file.filename,
            assignment_type=assignment_type,
            endpoint=endpoint,
            user_id=current_user.id,
            event_id=target_event_id,
        )
    except RuntimeError as e:
        raise server_error(str(e))

    await db.commit()

    return VPNImportResponse(
        success=True,
        message=f"Import queued. Poll /api/vpn/import-jobs/{job.id} for status.",
        job_id=job.id,
        status=job.status,
    )


@router.get("/import-jobs", response_model=VPNImportJobListResponse)
async def list_import_jobs(
    limit: int = Query(20, ge=1, le=100),
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    db: AsyncSession = Depends(get_db),
):
    """List the most recent VPN import jobs (admin only)."""
    result = await db.execute(
        select(VPNImportJob)
        .order_by(VPNImportJob.created_at.desc())
        .limit(limit)
    )
    jobs = list(result.scalars().all())
    return VPNImportJobListResponse(
        items=[_serialize_import_job(j) for j in jobs],
        total=len(jobs),
    )


@router.get("/import-jobs/{job_id}", response_model=VPNImportJobResponse)
async def get_import_job(
    job_id: int,
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    db: AsyncSession = Depends(get_db),
):
    """Get the status and progress of a single VPN import job (admin only)."""
    result = await db.execute(
        select(VPNImportJob).where(VPNImportJob.id == job_id)
    )
    job = result.scalar_one_or_none()
    if job is None:
        raise not_found("VPN import job not found")
    return _serialize_import_job(job)


@router.post("/import-jobs/{job_id}/retry", response_model=VPNImportJobResponse)
async def retry_import_job(
    job_id: int,
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    db: AsyncSession = Depends(get_db),
):
    """Reset a failed import job back to pending so the worker picks it up again."""
    import_service = VPNImportService(db)
    job = await import_service.retry_job(job_id)
    if job is None:
        raise not_found(
            "Job not found, or job is not in a retryable state (must be 'failed')"
        )
    return _serialize_import_job(job)


@router.delete("/import-jobs/{job_id}")
async def delete_import_job(
    job_id: int,
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    db: AsyncSession = Depends(get_db),
):
    """
    Delete a completed or failed VPN import job (admin only).

    Refuses to delete a job while it is processing.
    """
    import_service = VPNImportService(db)
    try:
        deleted = await import_service.delete_job(job_id)
    except ValueError as e:
        raise bad_request(str(e))
    if not deleted:
        raise not_found("VPN import job not found")
    return {"success": True, "deleted_id": job_id}


@router.get("/credentials/{vpn_id}", response_model=VPNCredentialResponse)
async def get_vpn_credential(
    vpn_id: int,
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    service: VPNService = Depends(get_vpn_service),
    db: AsyncSession = Depends(get_db)
):
    """Get a specific VPN credential (admin/sponsor only)."""
    vpn = await service.get_credential(vpn_id)
    if not vpn:
        raise not_found("VPN credential not found")

    return await build_vpn_response(vpn, db)


@router.get("/participant/{participant_id}/credentials")
async def get_participant_vpn_credentials(
    participant_id: int,
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    vpn_service: VPNService = Depends(get_vpn_service),
    participant_service: ParticipantService = Depends(get_participant_service),
    db: AsyncSession = Depends(get_db)
):
    """Get all VPN credentials for a participant (admin/sponsor only)."""
    participant = await participant_service.get_participant(participant_id)
    if not participant:
        raise not_found("Participant not found")

    # Check permission
    permissions.can_view_participant(current_user, participant)

    credentials = await vpn_service.get_user_credentials(participant_id)

    items = []
    for vpn in credentials:
        item = await build_vpn_response(vpn, db)
        items.append(item)

    return VPNMyCredentialsResponse(
        credentials=items,
        total=len(items)
    )


@router.get("/participant/{participant_id}/config/download")
async def download_participant_vpn_configs(
    participant_id: int,
    naming_pattern: str = Query("simnet_{ipv4_address}.conf", description="Filename pattern"),
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    vpn_service: VPNService = Depends(get_vpn_service),
    participant_service: ParticipantService = Depends(get_participant_service)
):
    """Download all WireGuard configs for a participant as ZIP (admin/sponsor only)."""
    import zipfile
    import io

    participant = await participant_service.get_participant(participant_id)
    if not participant:
        raise not_found("Participant not found")

    # Check permission
    permissions.can_view_participant(current_user, participant)

    credentials = await vpn_service.get_user_credentials(participant_id)
    if not credentials:
        raise not_found("Participant does not have any VPN credentials")

    # Create ZIP file in memory
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
        for i, vpn in enumerate(credentials, 1):
            config = await vpn_service.get_raw_config(vpn)
            filename = vpn_service.format_filename(naming_pattern, vpn, participant, i)
            zf.writestr(filename, config)

    zip_buffer.seek(0)

    from fastapi.responses import StreamingResponse
    return StreamingResponse(
        zip_buffer,
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename=vpn_configs_{participant.pandas_username or participant_id}.zip"
        }
    )


# ============== Participant Self-Service Endpoints ==============

@router.post("/request", response_model=VPNRequestResponse)
async def request_vpn_credentials(
    data: VPNRequestRequest,
    request: Request,
    current_user: User = Depends(require_cleared("vpn.request")),
    service: VPNService = Depends(get_vpn_service),
    db: AsyncSession = Depends(get_db)
):
    """
    Request VPN credentials (participant self-service).

    - Maximum 25 VPNs per request
    - Rate limited to prevent pool exhaustion
    - Requires VPN to be enabled for current active event
    - All requests are audited (success, rate-limited, and failures)
    """
    # Check if VPN is available for current event
    result = await db.execute(
        select(Event).where(Event.is_active == True).order_by(Event.year.desc())
    )
    active_event = result.scalar_one_or_none()

    if not active_event:
        raise forbidden("No active event found. VPN credentials are not currently available.")

    # Check VPN availability
    # Sponsors can request VPN in test mode, everyone else needs vpn_available
    vpn_allowed = provisioning_open(current_user, active_event)

    if not vpn_allowed:
        raise forbidden(f"VPN access for {active_event.name} is not yet available. Please check back closer to the event date.")

    # Check rate limit
    if check_rate_limit(current_user.id):
        # Log rate-limited request
        await create_vpn_audit_log(
            db=db,
            user_id=current_user.id,
            action="VPN_REQUEST_RATE_LIMITED",
            details={
                "requested_count": data.count,
                "event_id": active_event.id,
                "event_name": active_event.name,
                "reason": "Rate limit exceeded (max 3 requests per 5 minutes)"
            },
            request=request
        )
        raise rate_limited("Too many VPN requests. Please wait a few minutes before trying again.")

    count, message, vpns = await service.request_vpns(
        user_id=current_user.id,
        count=data.count,
        username=current_user.pandas_username,
        event_id=active_event.id,
    )

    # Get total VPNs for user
    total = await service.get_user_vpn_count(current_user.id)

    # Log the request result
    if count > 0:
        # Successful request
        await create_vpn_audit_log(
            db=db,
            user_id=current_user.id,
            action="VPN_REQUEST_SUCCESS",
            details={
                "requested_count": data.count,
                "assigned_count": count,
                "total_vpns": total,
                "event_id": active_event.id,
                "event_name": active_event.name,
                "vpn_ids": [vpn.id for vpn in vpns],
                "batch_id": vpns[0].request_batch_id if vpns else None
            },
            request=request
        )
    else:
        # Failed request (no credentials available)
        await create_vpn_audit_log(
            db=db,
            user_id=current_user.id,
            action="VPN_REQUEST_FAILED",
            details={
                "requested_count": data.count,
                "assigned_count": 0,
                "reason": "No available VPN credentials in pool",
                "event_id": active_event.id,
                "event_name": active_event.name
            },
            request=request
        )

    return VPNRequestResponse(
        success=count > 0,
        message=message,
        assigned_count=count,
        total_vpns=total
    )


@router.get("/my-credentials", response_model=VPNMyCredentialsResponse)
async def get_my_vpn_credentials(
    current_user: User = Depends(require_permission("vpn.view")),
    service: VPNService = Depends(get_vpn_service),
    db: AsyncSession = Depends(get_db)
):
    """Get all VPN credentials assigned to current user."""
    credentials = await service.get_user_credentials(current_user.id)

    items = []
    for vpn in credentials:
        item = await build_vpn_response(vpn, db)
        items.append(item)

    return VPNMyCredentialsResponse(
        credentials=items,
        total=len(items)
    )


@router.get("/my-config", response_model=VPNConfigResponse)
async def get_my_vpn_config(
    current_user: User = Depends(require_cleared("vpn.download")),
    service: VPNService = Depends(get_vpn_service)
):
    """Get current user's first WireGuard configuration (for backwards compatibility)."""
    vpn = await service.get_user_credential(current_user.id)
    if not vpn:
        raise not_found("You do not have any VPN credentials")

    config = await service.get_raw_config(vpn)
    filename = service.get_config_filename(current_user, vpn)

    return VPNConfigResponse(config=config, filename=filename)


@router.get("/my-config/download")
async def download_my_vpn_config(
    vpn_id: Optional[int] = Query(None, description="Specific VPN ID to download"),
    current_user: User = Depends(require_cleared("vpn.download")),
    service: VPNService = Depends(get_vpn_service),
    db: AsyncSession = Depends(get_db)
):
    """Download a specific WireGuard configuration file or the first one if no ID specified."""
    if vpn_id:
        # Download specific VPN by ID
        vpn = await service.get_credential(vpn_id)
        if not vpn:
            raise not_found("VPN credential not found")
        # Verify ownership
        if vpn.assigned_to_user_id != current_user.id:
            raise forbidden("This VPN credential is not assigned to you")
    else:
        # Download first VPN (backwards compatibility)
        vpn = await service.get_user_credential(current_user.id)
        if not vpn:
            raise not_found("You do not have any VPN credentials")

    # Get naming pattern from settings
    from app.models.app_setting import AppSetting
    result = await db.execute(
        select(AppSetting).where(AppSetting.key == 'vpn_naming_pattern')
    )
    setting = result.scalar_one_or_none()
    pattern = setting.value if setting else "simnet_{ipv4_address}.conf"

    config = await service.get_raw_config(vpn)
    filename = service.format_filename(pattern, vpn, current_user)

    return PlainTextResponse(
        content=config,
        media_type="text/plain",
        headers={
            "Content-Disposition": f"attachment; filename={filename}"
        }
    )


@router.get("/my-configs/download")
async def download_all_my_vpn_configs(
    naming_pattern: str = Query("simnet_{ipv4_address}.conf", description="Filename pattern"),
    current_user: User = Depends(require_cleared("vpn.download")),
    service: VPNService = Depends(get_vpn_service)
):
    """Download all WireGuard configs for current user as ZIP with SHA256 hash file."""
    import zipfile
    import io

    credentials = await service.get_user_credentials(current_user.id)
    if not credentials:
        raise not_found("You do not have any VPN credentials")

    # Create ZIP file in memory
    zip_buffer = io.BytesIO()
    hash_lines = []

    with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
        for i, vpn in enumerate(credentials, 1):
            config = await service.get_raw_config(vpn)
            filename = service.format_filename(naming_pattern, vpn, current_user, i)
            zf.writestr(filename, config)

            # Add hash to list
            if vpn.file_hash:
                hash_lines.append(f"{vpn.file_hash}  {filename}")

        # Add SHA256SUMS file
        if hash_lines:
            zf.writestr("SHA256SUMS", "\n".join(hash_lines) + "\n")

    zip_buffer.seek(0)

    from fastapi.responses import StreamingResponse
    return StreamingResponse(
        zip_buffer,
        media_type="application/zip",
        headers={
            "Content-Disposition": "attachment; filename=my_vpn_configs.zip"
        }
    )


@router.get("/my-request-batches", response_model=VPNRequestBatchesResponse)
async def get_my_request_batches(
    current_user: User = Depends(require_permission("vpn.view")),
    service: VPNService = Depends(get_vpn_service)
):
    """Get list of VPN request batches for current user."""
    batches = await service.get_user_request_batches(current_user.id)

    from app.schemas.vpn import VPNRequestBatch
    batch_items = [
        VPNRequestBatch(
            batch_id=b['batch_id'],
            requested_at=b['requested_at'],
            count=b['count']
        )
        for b in batches
    ]

    return VPNRequestBatchesResponse(
        batches=batch_items,
        total_batches=len(batch_items)
    )


@router.get("/download-batch/{batch_id}")
async def download_batch_configs(
    batch_id: str,
    naming_pattern: str = Query("simnet_{ipv4_address}.conf", description="Filename pattern"),
    current_user: User = Depends(require_cleared("vpn.download")),
    service: VPNService = Depends(get_vpn_service)
):
    """Download all VPN configs from a specific request batch as ZIP with SHA256 hash file."""
    import zipfile
    import io

    credentials = await service.get_credentials_by_batch(current_user.id, batch_id)
    if not credentials:
        raise not_found("No VPN credentials found for this batch")

    # Create ZIP file in memory
    zip_buffer = io.BytesIO()
    hash_lines = []

    with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
        for i, vpn in enumerate(credentials, 1):
            config = await service.get_raw_config(vpn)
            filename = service.format_filename(naming_pattern, vpn, current_user, i)
            zf.writestr(filename, config)

            # Add hash to list
            if vpn.file_hash:
                hash_lines.append(f"{vpn.file_hash}  {filename}")

        # Add SHA256SUMS file
        if hash_lines:
            zf.writestr("SHA256SUMS", "\n".join(hash_lines) + "\n")

    zip_buffer.seek(0)

    from fastapi.responses import StreamingResponse
    batch_short = batch_id[:8]  # Use first 8 chars of batch ID in filename
    return StreamingResponse(
        zip_buffer,
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename=vpn_batch_{batch_short}.zip"
        }
    )


@router.get("/available-count")
async def get_available_vpn_count(
    current_user: User = Depends(require_permission("vpn.view")),
    service: VPNService = Depends(get_vpn_service)
):
    """Get count of available VPN credentials in the active event's pool (0 if none)."""
    active_event = await EventService(service.session).get_active_event()
    if active_event is None:
        return {"available_count": 0}
    count = await service.get_available_count(event_id=active_event.id)
    return {"available_count": count}


def _serialize_delete_job(job: VPNDeleteJob) -> VPNDeleteJobResponse:
    """Convert a VPNDeleteJob ORM row to its response schema."""
    error_items: list[str] = []
    if job.errors and isinstance(job.errors, dict):
        items = job.errors.get("items")
        if isinstance(items, list):
            error_items = [str(x) for x in items]
    event_id = None
    if isinstance(job.target_ids, dict) and job.target_ids.get("event_id") is not None:
        event_id = int(job.target_ids["event_id"])
    return VPNDeleteJobResponse(
        id=job.id,
        status=job.status,
        mode=job.mode,
        event_id=event_id,
        total_credentials=job.total_credentials,
        processed_credentials=job.processed_credentials,
        deleted_count=job.deleted_count,
        failed_count=job.failed_count,
        errors=error_items,
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        last_error=job.last_error,
        created_by_user_id=job.created_by_user_id,
    )


@router.post("/bulk-delete", response_model=VPNBulkDeleteResponse)
async def bulk_delete_vpn_credentials(
    request: VPNBulkDeleteRequest,
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    db: AsyncSession = Depends(get_db),
):
    """
    Queue a bulk delete of multiple VPN credentials by ID (admin only).

    The deletion runs asynchronously in a background task. Progress can be
    polled via ``GET /api/vpn/delete-jobs/{job_id}``. Requires admin role.
    """
    if not request.vpn_ids:
        raise bad_request("No VPN credential IDs provided")

    delete_service = VPNDeleteService(db)
    try:
        job = await delete_service.queue_delete_by_ids(
            vpn_ids=request.vpn_ids, user_id=current_user.id
        )
    except ValueError as e:
        raise bad_request(str(e))
    await db.commit()

    return VPNBulkDeleteResponse(
        success=True,
        message=f"Bulk delete queued. Poll /api/vpn/delete-jobs/{job.id} for status.",
        job_id=job.id,
        status=job.status,
    )


async def _audit_delete_job(db, request: Request, user: User, job: VPNDeleteJob, **details) -> None:
    ip_address, user_agent = extract_client_metadata(request)
    await AuditService(db).log(
        action="VPN_DELETE_QUEUED",
        user_id=user.id,
        resource_type="VPN",
        details={"job_id": job.id, "mode": job.mode,
                 "count": job.total_credentials, **details},
        ip_address=ip_address,
        user_agent=user_agent,
    )


@router.post("/delete-all", response_model=VPNBulkDeleteResponse)
async def delete_all_vpn_credentials(
    data: VPNDeleteAllRequest,
    request: Request,
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    db: AsyncSession = Depends(get_db),
):
    """
    Queue a delete of every VPN credential, in every event (admin only).

    The body must carry ``{"confirm": "DELETE ALL VPN CREDENTIALS"}`` (400
    otherwise): this also wipes the next event's pool. Prefer archiving the
    event, or delete-by-event. Progress: ``GET /api/vpn/delete-jobs/{job_id}``.
    """
    if data.confirm != DELETE_ALL_CONFIRM_PHRASE:
        raise bad_request(f'Type "{DELETE_ALL_CONFIRM_PHRASE}" to confirm')
    delete_service = VPNDeleteService(db)
    job = await delete_service.queue_delete_all(user_id=current_user.id)
    await _audit_delete_job(db, request, current_user, job)
    await db.commit()

    return VPNBulkDeleteResponse(
        success=True,
        message=f"Delete-all queued. Poll /api/vpn/delete-jobs/{job.id} for status.",
        job_id=job.id,
        status=job.status,
    )


@router.post("/delete-by-event", response_model=VPNBulkDeleteResponse)
async def delete_vpn_credentials_by_event(
    data: VPNDeleteByEventRequest,
    request: Request,
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    db: AsyncSession = Depends(get_db),
):
    """
    Queue a delete of one event's whole VPN pool (#46).

    ``expected_count`` must equal the pool size now (409 otherwise), so
    nobody deletes rows they didn't see. Archiving the event does this too;
    this is for a pool imported into the wrong event, or a cancelled event.
    """
    event = (await db.execute(select(Event).where(Event.id == data.event_id))).scalar_one_or_none()
    if event is None:
        raise not_found("Event", data.event_id)
    delete_service = VPNDeleteService(db)
    try:
        job = await delete_service.queue_delete_by_event(
            data.event_id, data.expected_count, user_id=current_user.id
        )
    except DeleteCountMismatch as e:
        raise conflict(str(e))
    await _audit_delete_job(db, request, current_user, job, event_id=data.event_id)
    await db.commit()

    return VPNBulkDeleteResponse(
        success=True,
        message=f"Delete of event {data.event_id}'s VPN pool queued. Poll /api/vpn/delete-jobs/{job.id} for status.",
        job_id=job.id,
        status=job.status,
    )


@router.post("/delete-unscoped", response_model=VPNBulkDeleteResponse)
async def delete_unscoped_vpn_credentials(
    data: VPNDeleteUnscopedRequest,
    request: Request,
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    db: AsyncSession = Depends(get_db),
):
    """
    Queue a delete of every unscoped VPN credential (no event; imported
    before pools were per event). ``expected_count`` must equal the unscoped
    count now (409 otherwise).
    """
    delete_service = VPNDeleteService(db)
    try:
        job = await delete_service.queue_delete_unscoped(
            data.expected_count, user_id=current_user.id
        )
    except DeleteCountMismatch as e:
        raise conflict(str(e))
    await _audit_delete_job(db, request, current_user, job)
    await db.commit()

    return VPNBulkDeleteResponse(
        success=True,
        message=f"Delete of unscoped VPN credentials queued. Poll /api/vpn/delete-jobs/{job.id} for status.",
        job_id=job.id,
        status=job.status,
    )


@router.get("/delete-jobs", response_model=VPNDeleteJobListResponse)
async def list_delete_jobs(
    limit: int = Query(20, ge=1, le=100),
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    db: AsyncSession = Depends(get_db),
):
    """List the most recent VPN bulk-delete jobs (admin only)."""
    result = await db.execute(
        select(VPNDeleteJob)
        .order_by(VPNDeleteJob.created_at.desc())
        .limit(limit)
    )
    jobs = list(result.scalars().all())
    return VPNDeleteJobListResponse(
        items=[_serialize_delete_job(j) for j in jobs],
        total=len(jobs),
    )


@router.get("/delete-jobs/{job_id}", response_model=VPNDeleteJobResponse)
async def get_delete_job(
    job_id: int,
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    db: AsyncSession = Depends(get_db),
):
    """Get the status and progress of a single VPN bulk-delete job (admin only)."""
    result = await db.execute(
        select(VPNDeleteJob).where(VPNDeleteJob.id == job_id)
    )
    job = result.scalar_one_or_none()
    if job is None:
        raise not_found("VPN delete job not found")
    return _serialize_delete_job(job)


@router.post("/delete-jobs/{job_id}/retry", response_model=VPNDeleteJobResponse)
async def retry_delete_job(
    job_id: int,
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    db: AsyncSession = Depends(get_db),
):
    """Reset a failed delete job back to pending so the worker picks it up again."""
    delete_service = VPNDeleteService(db)
    job = await delete_service.retry_job(job_id)
    if job is None:
        raise not_found(
            "Job not found, or job is not in a retryable state (must be 'failed')"
        )
    return _serialize_delete_job(job)


@router.delete("/delete-jobs/{job_id}")
async def delete_delete_job(
    job_id: int,
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    db: AsyncSession = Depends(get_db),
):
    """
    Delete a completed or failed VPN delete-job row (admin only).

    Refuses to delete a job while it is processing.
    """
    delete_service = VPNDeleteService(db)
    try:
        deleted = await delete_service.delete_job(job_id)
    except ValueError as e:
        raise bad_request(str(e))
    if not deleted:
        raise not_found("VPN delete job not found")
    return {"success": True, "deleted_id": job_id}


@router.get("/naming-pattern")
async def get_vpn_naming_pattern(
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_db)
):
    """
    Get the global VPN filename naming pattern.

    Available to all authenticated users.
    """
    result = await db.execute(
        select(AppSetting).where(AppSetting.key == 'vpn_naming_pattern')
    )
    setting = result.scalar_one_or_none()

    # Return default if not found
    pattern = setting.value if setting else 'simnet_{ipv4_address}.conf'

    return {"pattern": pattern}


@router.post("/naming-pattern")
async def set_vpn_naming_pattern(
    pattern: str = Query(..., description="Naming pattern for VPN config files"),
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    db: AsyncSession = Depends(get_db)
):
    """
    Set the global VPN filename naming pattern.

    Requires admin role. This pattern will be used by all participants when downloading VPN configs.
    """
    from sqlalchemy.dialects.postgresql import insert

    # Upsert the setting
    stmt = insert(AppSetting).values(
        key='vpn_naming_pattern',
        value=pattern,
        description='Default filename pattern for VPN config downloads'
    ).on_conflict_do_update(
        index_elements=['key'],
        set_={'value': pattern, 'updated_at': func.now()}
    )

    await db.execute(stmt)
    await db.commit()

    return {"success": True, "pattern": pattern}


# ─── VPN Assignment Type Management ─────────────────────────────────────────


@router.patch("/credentials/{vpn_id}/assignment-type", response_model=VPNUpdateAssignmentTypeResponse)
async def update_vpn_assignment_type(
    vpn_id: int,
    data: VPNUpdateAssignmentTypeRequest,
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    service: VPNService = Depends(get_vpn_service)
):
    """
    Update VPN credential assignment type (admin only).

    Can only change assignment type if VPN is not currently assigned to a user or instance.

    Assignment types:
    - USER_REQUESTABLE: Available for participant self-service requests
    - INSTANCE_AUTO_ASSIGN: Automatically assigned to instances in events with vpn_available=true
    - RESERVED: Held in reserve, not available for auto-assignment
    """
    success, message = await service.update_assignment_type(vpn_id, data.assignment_type)

    if not success:
        if "not found" in message.lower():
            raise not_found("VPN credential", vpn_id)
        raise bad_request(message)

    return VPNUpdateAssignmentTypeResponse(
        success=True,
        message=message,
        vpn_id=vpn_id,
        new_assignment_type=data.assignment_type
    )


@router.post("/bulk-update-assignment-type", response_model=VPNBulkUpdateAssignmentTypeResponse)
async def bulk_update_vpn_assignment_type(
    data: VPNBulkUpdateAssignmentTypeRequest,
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    service: VPNService = Depends(get_vpn_service)
):
    """
    Bulk update VPN credential assignment types (admin only).

    Updates multiple VPN credentials to the same assignment type.
    Skips VPNs that are currently assigned to users or instances.
    """
    success_count, skipped_count, errors = await service.bulk_update_assignment_type(
        data.vpn_ids,
        data.assignment_type
    )

    return VPNBulkUpdateAssignmentTypeResponse(
        success=success_count > 0,
        message=f"Updated {success_count} VPN(s), skipped {skipped_count}",
        success_count=success_count,
        skipped_count=skipped_count,
        errors=errors[:10]  # Limit error messages
    )


@router.get("/stats/instance-pool", response_model=VPNInstancePoolStats)
async def get_instance_pool_stats(
    event_id: Optional[int] = Query(None, description="Only this event's pool (default: all)"),
    current_user: User = Depends(require_permission("vpn.manage_pool")),
    service: VPNService = Depends(get_vpn_service)
):
    """
    Get statistics for INSTANCE_AUTO_ASSIGN VPN pool (admin only).

    Returns counts of total, available, and assigned INSTANCE_AUTO_ASSIGN VPNs.
    Useful for monitoring VPN pool capacity before creating events.
    """
    stats = await service.get_instance_pool_stats(event_id=event_id)

    return VPNInstancePoolStats(
        total=stats["total"],
        available=stats["available"],
        assigned=stats["assigned"],
        unscoped_count=stats["unscoped_count"],
    )
