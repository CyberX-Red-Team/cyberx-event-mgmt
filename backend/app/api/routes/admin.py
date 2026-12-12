"""Admin API routes for participant management."""
import logging
import secrets
from typing import Optional, List
from fastapi import APIRouter, Depends, HTTPException, status, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, update
from sqlalchemy.orm import selectinload

from app.api.exceptions import not_found, forbidden, bad_request, conflict, server_error
from app.utils.encryption import EncryptionError, encrypt_field

from app.dependencies import (
    get_db,
    get_current_active_user,
    require_permission,
    permissions
)
from app.api.utils.request import extract_client_metadata
from app.api.utils.pagination import calculate_pagination
from app.api.utils.response_builders import build_participant_response
from app.api.utils.dependencies import (
    get_participant_service,
    get_vpn_service
)
from app.models.user import User, UserRole
from app.services.participant_service import ParticipantService
from app.services.audit_service import AuditService
from app.schemas.participant import (
    ParticipantCreate,
    ParticipantUpdate,
    ParticipantResponse,
    ParticipantListResponse,
    ParticipantStats,
    BulkActionRequest,
    BulkActionResponse,
    PasswordResetResponse,
    RoleUpdateRequest,
    SponsorAssignRequest,
    MySponsoredParticipantsResponse,
)
from app.schemas.role import RoleAssignRequest, PermissionOverrideUpdate
from app.models.role import Role
from app.schemas.vpn import VPNStats
from app.schemas.dashboard import DashboardStats, DashboardResponse
from app.schemas.audit import (
    AuditLogResponse,
    AuditLogListResponse,
    AuditLogStats
)
from app.models.audit_log import AuditLog
from app.models.email_queue import EmailQueue, EmailBatchLog
from app.services.email_queue_service import EmailQueueService
from datetime import datetime, timedelta, timezone, date
from app.services.vpn_service import VPNService


router = APIRouter(prefix="/api/admin", tags=["Admin"])
logger = logging.getLogger(__name__)


def _event_private_key_for_admin(event):
    """Decrypted event private key for the admin edit form, or None if it
    can't be decrypted (logged)."""
    try:
        return event.get_ssh_private_key()
    except EncryptionError:
        logger.error("Event %s SSH private key could not be decrypted (check ENCRYPTION_KEY)", event.id)
        return None


@router.get("/participants", response_model=ParticipantListResponse)
async def list_participants(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=100, description="Items per page"),
    search: Optional[str] = Query(None, description="Search term"),
    confirmed: Optional[str] = Query(None, description="Filter by confirmed status"),
    has_vpn: Optional[bool] = Query(None, description="Filter by VPN status"),
    is_active: Optional[bool] = Query(None, description="Filter by active status"),
    email_status: Optional[str] = Query(None, description="Filter by email status"),
    role: Optional[str] = Query(None, description="Filter by base role type"),
    role_id: Optional[int] = Query(None, description="Filter by specific role ID"),
    country: Optional[str] = Query(None, description="Filter by country"),
    sponsor_id: Optional[int] = Query(None, description="Filter by sponsor ID"),
    sort_by: str = Query("created_at", description="Sort field"),
    sort_order: str = Query("desc", description="Sort order: asc or desc"),
    group_by: Optional[str] = Query(None, description="Group by column (disables pagination)"),
    current_user: User = Depends(require_permission("participants.view")),
    service: ParticipantService = Depends(get_participant_service),
    db: AsyncSession = Depends(get_db)
):
    """
    List participants with filtering and pagination.

    - participants.view_all sees every participant
    - participants.view alone is scoped to the caller's own invitees
    """
    # Scope to own invitees unless the caller may see everyone. Overrides any
    # sponsor_id supplied by the client.
    if not current_user.has_permission("participants.view_all"):
        sponsor_id = current_user.id

    participants, total = await service.list_participants(
        page=page,
        page_size=page_size,
        search=search,
        confirmed=confirmed,
        has_vpn=has_vpn,
        is_active=is_active,
        email_status=email_status,
        sort_by=sort_by,
        sort_order=sort_order,
        role=role,
        role_id=role_id,
        country=country,
        sponsor_id=sponsor_id,
        group_by=group_by,
    )

    # Build responses with VPN info
    items = []
    for p in participants:
        item = await build_participant_response(p, db)
        items.append(item)

    if group_by:
        return ParticipantListResponse(
            items=items,
            total=total,
            page=1,
            page_size=total or 1,
            total_pages=1
        )

    _, total_pages = calculate_pagination(total, page, page_size)

    return ParticipantListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages
    )


@router.get("/participants/stats", response_model=ParticipantStats)
async def get_participant_stats(
    current_user: User = Depends(require_permission("participants.view")),
    service: ParticipantService = Depends(get_participant_service)
):
    """
    Get participant statistics for the dashboard.

    Scoped the same way as the participant list: participants.view_all sees
    totals for everyone, participants.view alone sees only its own invitees.
    """
    scope_sponsor_id = (
        None if current_user.has_permission("participants.view_all") else current_user.id
    )
    stats = await service.get_statistics(sponsor_id=scope_sponsor_id)
    return ParticipantStats(**stats)


@router.get("/dashboard", response_model=DashboardResponse)
async def get_dashboard(
    current_user: User = Depends(require_permission("participants.view")),
    participant_service: ParticipantService = Depends(get_participant_service),
    vpn_service: VPNService = Depends(get_vpn_service)
):
    """
    Get combined dashboard statistics.

    Participant counts are scoped to the caller's own invitees unless they have
    participants.view_all. The VPN counts are the active event's pool (#46;
    zeros when no event is active); unscoped_count is global.
    """
    from app.services.event_service import EventService

    scope_sponsor_id = (
        None if current_user.has_permission("participants.view_all") else current_user.id
    )
    participant_stats = await participant_service.get_statistics(sponsor_id=scope_sponsor_id)
    active_event = await EventService(vpn_service.session).get_active_event()
    if active_event is not None:
        vpn_stats = await vpn_service.get_statistics(event_id=active_event.id)
    else:
        vpn_stats = {
            "total_credentials": 0,
            "available_count": 0,
            "assigned_count": 0,
            "unscoped_count": await vpn_service.get_unscoped_count(),
        }

    return DashboardResponse(
        stats=DashboardStats(
            participants=ParticipantStats(**participant_stats),
            vpn=VPNStats(**vpn_stats)
        ),
        recent_participants=[],
        recent_vpn_assignments=[]
    )


@router.get("/participants/{participant_id}", response_model=ParticipantResponse)
async def get_participant(
    participant_id: int,
    current_user: User = Depends(require_permission("participants.view")),
    service: ParticipantService = Depends(get_participant_service),
    db: AsyncSession = Depends(get_db)
):
    """Get a specific participant by ID."""
    participant = await service.get_participant(participant_id)
    if not participant:
        raise not_found("Participant")

    # Check permission to view this participant
    permissions.can_view_participant(current_user, participant)

    return await build_participant_response(participant, db)


@router.post("/participants", response_model=ParticipantResponse, status_code=status.HTTP_201_CREATED)
async def create_participant(
    data: ParticipantCreate,
    request: Request,
    current_user: User = Depends(require_permission("participants.create")),
    service: ParticipantService = Depends(get_participant_service),
    db: AsyncSession = Depends(get_db)
):
    """
    Create a new participant.

    - Admins can create participants with any role and sponsor
    - Sponsors can only create participants with themselves as sponsor
    """
    # Do-not-invite list first, so nothing else about the person is revealed
    from app.services.invite_suppression_service import (
        InviteSuppressionService, SUPPRESSED_MESSAGE,
    )
    if await InviteSuppressionService(db).is_suppressed(data.email):
        raise conflict(SUPPRESSED_MESSAGE)

    # Check if email already exists
    existing = await service.get_participant_by_email(data.email)
    if existing:
        sponsor_info = "no sponsor"
        if existing.sponsor_id:
            sponsor = await service.get_participant(existing.sponsor_id)
            if sponsor:
                sponsor_info = f"{sponsor.first_name} {sponsor.last_name} ({sponsor.email})"
            else:
                sponsor_info = f"sponsor ID {existing.sponsor_id}"

        raise conflict(
            f"User with email '{data.email}' already exists. "
            f"Name: {existing.first_name} {existing.last_name}, "
            f"Role: {existing.role}, "
            f"Sponsor: {sponsor_info}"
        )

    # Determine sponsor_id
    sponsor_id = data.sponsor_id

    # Resolve role from role_id or legacy role enum
    target_role = None
    if data.role_id:
        role_result = await db.execute(select(Role).where(Role.id == data.role_id))
        target_role = role_result.scalar_one_or_none()
        if not target_role:
            raise bad_request(f"Role with ID {data.role_id} not found")
        role_value = target_role.base_type
    else:
        role_value = data.role.value if data.role else UserRole.INVITEE.value
        # Default to matching system role so role_id is always populated
        role_result = await db.execute(
            select(Role).where(Role.slug == role_value, Role.is_system == True)
        )
        target_role = role_result.scalar_one_or_none()

    if not current_user.is_admin_role:
        # Sponsors can only create participants they sponsor
        sponsor_id = current_user.id
        # Sponsors can only create invitee-type roles
        if role_value != "invitee":
            raise forbidden("Only administrators can create admin or sponsor users")
        # If sponsor has allowed_role_ids, enforce restriction
        if target_role and current_user.role_obj and current_user.role_obj.allowed_role_ids:
            if target_role.id not in current_user.role_obj.allowed_role_ids:
                raise forbidden(f"You are not allowed to create participants with the '{target_role.name}' role")

    # Pass role_id at creation time (avoids detached instance issues from post-commit updates)
    target_role_id = target_role.id if target_role else None
    participant = await service.create_participant(
        email=data.email,
        first_name=data.first_name,
        last_name=data.last_name,
        country=data.country,
        confirmed=data.confirmed,
        pandas_username=data.pandas_username,
        pandas_password=data.pandas_password,
        discord_username=data.discord_username,
        sponsor_email=data.sponsor_email,
        sponsor_id=sponsor_id,
        role=role_value,
        role_id=target_role_id,
        is_admin=data.is_admin
    )

    # Re-fetch with relationships
    participant = await service.get_participant(participant.id)

    # Audit log
    ip_address, user_agent = extract_client_metadata(request)
    audit_service = AuditService(db)
    await audit_service.log_user_create(
        user_id=current_user.id,
        created_user_id=participant.id,
        details={
            "email": data.email,
            "role": role_value,
            "sponsor_id": sponsor_id
        },
        ip_address=ip_address,
        user_agent=user_agent
    )

    # Reload participant with relationships for response
    participant = await service.get_participant(participant.id)

    # Trigger workflow for admin/sponsor creation (send welcome email with portal password)
    # Both admins and sponsors need immediate portal access to manage participants.
    # IMPORTANT: Use the password already generated by create_participant() rather than
    # generating a second one. A separate temp_password override via ORM attribute
    # assignment does not persist reliably due to expire_on_commit=False causing
    # identity map staleness after create_participant()'s multiple commits.
    if participant.role in [UserRole.ADMIN.value, UserRole.SPONSOR.value]:
        from app.services.workflow_service import WorkflowService
        from app.models.email_workflow import WorkflowTriggerEvent
        from app.config import get_settings

        settings = get_settings()
        workflow_service = WorkflowService(db)

        # Determine trigger event based on role
        trigger_event = (
            WorkflowTriggerEvent.ADMIN_CREATED
            if participant.role == UserRole.ADMIN.value
            else WorkflowTriggerEvent.SPONSOR_CREATED
        )

        # Use the password and hash already set by create_participant().
        # This guarantees the emailed password matches the stored hash.
        portal_password = participant.pandas_password
        portal_phonetic = participant.password_phonetic

        if not portal_password:
            logger.error(
                "No password available for %s %s (%s) — skipping welcome email",
                participant.role, participant.id, participant.email
            )
        else:
            # Role-specific template variables
            role_template_vars = {
                UserRole.ADMIN.value: {
                    "role": "Admin",
                    "role_label": "ADMIN",
                    "role_upper": "ADMINISTRATOR",
                    "role_display": "Administrator",
                    "a_or_an": "an",
                },
                UserRole.SPONSOR.value: {
                    "role": "Sponsor",
                    "role_label": "SPONSOR",
                    "role_upper": "SPONSOR",
                    "role_display": "Sponsor",
                    "a_or_an": "a",
                },
            }

            email_custom_vars = {
                "first_name": participant.first_name,
                "last_name": participant.last_name,
                **role_template_vars[participant.role],
                "email": participant.email,
                "password": portal_password,
                "password_phonetic": portal_phonetic or "",
                "login_url": f"{settings.FRONTEND_URL}/login",
                "support_email": settings.SENDGRID_FROM_EMAIL,
            }

            logger.info(
                "Triggering %s workflow for %s %s with vars: %s",
                trigger_event, participant.role, participant.id,
                list(email_custom_vars.keys())
            )

            queued = await workflow_service.trigger_workflow(
                trigger_event=trigger_event,
                user_id=participant.id,
                custom_vars=email_custom_vars,
            )

            logger.info(
                "Workflow %s for %s %s: %d email(s) queued",
                trigger_event, participant.role, participant.id, queued
            )

    # Check if there's an active event and queue invitation email
    from app.services.event_service import EventService
    event_service = EventService(db)
    active_event = await event_service.get_active_event()

    # Determine if invitation should be sent based on event settings
    should_send_invitation = False
    if active_event and participant.role in ['invitee', 'sponsor']:
        # Check EventParticipation status for current event
        from app.models.event import ParticipationStatus
        participation = await participant.get_current_event_participation(db)

        # Send only if not yet confirmed/declined (invited, no_response, or no record yet)
        if not participation or participation.status in [
            ParticipationStatus.INVITED.value,
            ParticipationStatus.NO_RESPONSE.value
        ]:
            # TEST MODE ALWAYS RESTRICTS: Only send to sponsors if test mode is enabled
            if active_event.test_mode:
                should_send_invitation = (participant.role == 'sponsor')
            else:
                # Normal mode: Send if registration is open
                should_send_invitation = active_event.registration_open

    if should_send_invitation:
        # Queue invitation email using helper function
        from app.services.email_service import queue_invitation_email_for_user

        await queue_invitation_email_for_user(
            user=participant,
            event=active_event,
            session=db,
            force=False
        )
        await db.commit()

        logger.info(f"Queued invitation email for new participant {participant.id}")

    # Note: Invitation blocking is logged in participant_service.create_participant()
    return await build_participant_response(participant, db)


@router.put("/participants/{participant_id}", response_model=ParticipantResponse)
async def update_participant(
    participant_id: int,
    data: ParticipantUpdate,
    request: Request,
    current_user: User = Depends(require_permission("participants.edit", "participants.view_all")),
    service: ParticipantService = Depends(get_participant_service),
    db: AsyncSession = Depends(get_db)
):
    """
    Update any participant. Admin-level only.

    This schema accepts fields that change authentication and role state
    (pandas_password, role_id, is_admin, is_active), so it requires
    participants.view_all in addition to participants.edit.

    Sponsors edit their own invitees through
    PUT /api/sponsors/my-invitees/{invitee_id}, which enforces ownership and
    accepts a restricted field set.

    NOTE: Username (pandas_username) is auto-generated and cannot be manually edited.
    """
    # Get the participant first to check permissions
    participant = await service.get_participant(participant_id)
    if not participant:
        raise not_found("Participant")

    # Check permission to edit this participant
    permissions.can_edit_participant(current_user, participant)

    # Sponsors cannot change role or sponsor_id
    if not current_user.is_admin_role:
        if data.role is not None:
            raise forbidden("Only administrators can change user roles")
        if data.sponsor_id is not None:
            raise forbidden("Only administrators can change sponsor assignments")

    # Check if email is being changed to one that already exists
    if data.email:
        existing = await service.get_participant_by_email(data.email)
        if existing and existing.id != participant_id:
            sponsor_info = "no sponsor"
            if existing.sponsor_id:
                sponsor = await service.get_participant(existing.sponsor_id)
                if sponsor:
                    sponsor_info = f"{sponsor.first_name} {sponsor.last_name} ({sponsor.email})"
                else:
                    sponsor_info = f"sponsor ID {existing.sponsor_id}"

            raise conflict(
                f"User with email '{data.email}' already exists. "
                f"Name: {existing.first_name} {existing.last_name}, "
                f"Role: {existing.role}, "
                f"Sponsor: {sponsor_info}"
            )

    # Convert role enum to string value if provided
    update_data = data.model_dump(exclude_unset=True)
    if 'role' in update_data and update_data['role'] is not None:
        update_data['role'] = update_data['role'].value

    # If role_id is provided, resolve role and sync base type fields
    if 'role_id' in update_data and update_data['role_id'] is not None:
        role_result = await db.execute(select(Role).where(Role.id == update_data['role_id']))
        target_role = role_result.scalar_one_or_none()
        if not target_role:
            raise bad_request(f"Role with ID {update_data['role_id']} not found")
        # Sync legacy fields from role
        update_data['role'] = target_role.base_type
        update_data['is_admin'] = target_role.base_type == 'admin'

    # Block elevation to admin if user has event participation history
    new_role = update_data.get('role')
    if new_role == UserRole.ADMIN.value and participant.role != UserRole.ADMIN.value:
        from app.models.event import EventParticipation
        ep_count_result = await db.execute(
            select(func.count(EventParticipation.id))
            .where(EventParticipation.user_id == participant_id)
        )
        ep_count = ep_count_result.scalar() or 0
        if ep_count > 0:
            raise bad_request(
                f"Cannot elevate {participant.email} to admin — they have participation "
                f"history ({ep_count} event(s)). Create a separate admin account instead."
            )

    participant = await service.update_participant(
        participant_id,
        **update_data
    )

    # Audit log
    ip_address, user_agent = extract_client_metadata(request)
    audit_service = AuditService(db)
    await audit_service.log_user_update(
        user_id=current_user.id,
        updated_user_id=participant_id,
        changes=update_data,
        ip_address=ip_address,
        user_agent=user_agent
    )

    return await build_participant_response(participant, db)


@router.delete("/participants/{participant_id}")
async def delete_participant(
    participant_id: int,
    request: Request,
    current_user: User = Depends(require_permission("participants.remove")),
    service: ParticipantService = Depends(get_participant_service),
    db: AsyncSession = Depends(get_db)
):
    """
    Delete a participant.

    - Admins can delete any participant
    - Sponsors can only delete participants they sponsor
    """
    # Get the participant first to check permissions
    participant = await service.get_participant(participant_id)
    if not participant:
        raise not_found("Participant")

    # Check permission to delete this participant
    permissions.can_delete_participant(current_user, participant)

    success = await service.delete_participant(participant_id)
    if not success:
        raise not_found("Participant")

    # Audit log: IDs only, so the entry doesn't re-store the deleted person's identity
    ip_address, user_agent = extract_client_metadata(request)
    audit_service = AuditService(db)
    await audit_service.log_user_delete(
        user_id=current_user.id,
        deleted_user_id=participant_id,
        ip_address=ip_address,
        user_agent=user_agent
    )

    return {"message": "Participant deleted successfully"}


@router.post("/participants/bulk", response_model=BulkActionResponse)
async def bulk_action(
    data: BulkActionRequest,
    request: Request,
    current_user: User = Depends(require_permission("participants.edit", "participants.view_all")),
    service: ParticipantService = Depends(get_participant_service),
    db: AsyncSession = Depends(get_db)
):
    """
    Perform bulk actions on participants. Admin-level only.

    The participant_ids are acted on without any ownership scoping, so this
    requires participants.view_all.
    """
    audit_service = AuditService(db)

    if data.action == "activate":
        count, failed = await service.bulk_activate(data.participant_ids)

        # Audit log
        ip_address, user_agent = extract_client_metadata(request)
        await audit_service.log_bulk_action(
            user_id=current_user.id,
            action="activate",
            affected_user_ids=data.participant_ids,
            ip_address=ip_address,
            user_agent=user_agent
        )

        return BulkActionResponse(
            success=True,
            message=f"Activated {count} participants",
            affected_count=count,
            failed_ids=failed
        )
    elif data.action == "deactivate":
        count, failed = await service.bulk_deactivate(data.participant_ids)

        # Audit log
        ip_address, user_agent = extract_client_metadata(request)
        await audit_service.log_bulk_action(
            user_id=current_user.id,
            action="deactivate",
            affected_user_ids=data.participant_ids,
            ip_address=ip_address,
            user_agent=user_agent
        )

        return BulkActionResponse(
            success=True,
            message=f"Deactivated {count} participants",
            affected_count=count,
            failed_ids=failed
        )
    else:
        raise bad_request(f"Unknown action: {data.action}")


@router.post("/participants/{participant_id}/reset-password", response_model=PasswordResetResponse)
async def reset_participant_password(
    participant_id: int,
    request: Request,
    current_user: User = Depends(require_permission("admin.manage_users")),
    service: ParticipantService = Depends(get_participant_service),
    db: AsyncSession = Depends(get_db)
):
    """
    Send a password reset link to a participant.

    Generates a reset token and triggers the PASSWORD_RESET workflow,
    which emails the participant a secure link to choose their own password.

    - Admins can reset any participant's password
    - Sponsors can only reset passwords for participants they sponsor
    """
    from datetime import timedelta
    from app.services.workflow_service import WorkflowService
    from app.models.email_workflow import WorkflowTriggerEvent
    from app.config import get_settings

    # Get the participant first to check permissions
    participant = await service.get_participant(participant_id)
    if not participant:
        raise not_found("Participant")

    # Check permission to edit this participant
    permissions.can_edit_participant(current_user, participant)

    # Generate reset token (same flow as self-service)
    reset_token = secrets.token_urlsafe(32)
    reset_expires = datetime.now(timezone.utc) + timedelta(minutes=15)

    # Write through the session we commit: participant was loaded by the service, and
    # setting attributes on it doesn't reach `db` if the two ever differ (#31).
    await db.execute(
        update(User)
        .where(User.id == participant.id)
        .values(password_reset_token=reset_token, password_reset_expires=reset_expires)
    )
    await db.commit()

    # Trigger PASSWORD_RESET workflow (sends reset link email)
    settings = get_settings()
    reset_url = f"{settings.FRONTEND_URL}/reset-password?token={reset_token}"

    workflow_service = WorkflowService(db)
    await workflow_service.trigger_workflow(
        trigger_event=WorkflowTriggerEvent.PASSWORD_RESET,
        user_id=participant.id,
        custom_vars={
            "reset_url": reset_url,
            "reset_token": reset_token,
            "first_name": participant.first_name,
            "last_name": participant.last_name,
            "email": participant.email,
            "expiry_time": "15 minutes",
        }
    )

    # Audit log
    ip_address, user_agent = extract_client_metadata(request)
    audit_service = AuditService(db)
    await audit_service.log_password_reset(
        user_id=current_user.id,
        target_user_id=participant_id,
        ip_address=ip_address,
        user_agent=user_agent
    )

    return PasswordResetResponse(
        success=True,
        message=f"Password reset link sent to {participant.email}"
    )


@router.post("/participants/{participant_id}/resend-invitation")
async def resend_participant_invitation(
    participant_id: int,
    request: Request,
    current_user: User = Depends(require_permission("participants.invite")),
    service: ParticipantService = Depends(get_participant_service),
    db: AsyncSession = Depends(get_db)
):
    """
    Resend invitation email to a participant.

    - Admins can resend invitations to any participant
    - Sponsors can only resend invitations to participants they sponsor
    - Generates a new confirmation code and bypasses 24-hour duplicate protection
    - Only sends to participants with role 'invitee' or 'sponsor' who haven't confirmed yet
    """
    # Get the participant first to check permissions
    participant = await service.get_participant(participant_id)
    if not participant:
        raise not_found("Participant")

    # Check permission to edit this participant
    permissions.can_edit_participant(current_user, participant)

    # Validate participant is eligible for invitation resend
    if participant.role not in ['invitee', 'sponsor']:
        raise bad_request(f"Cannot resend invitation to {participant.role} role. Only invitees and sponsors can receive invitations.")

    # Check EventParticipation status for current event
    from app.models.event import ParticipationStatus
    participation = await participant.get_current_event_participation(db)
    if participation and participation.status == ParticipationStatus.CONFIRMED.value:
        raise bad_request("Participant has already confirmed for current event. Cannot resend invitation to confirmed users.")

    if not participant.is_active:
        raise bad_request("Cannot resend invitation to inactive participant.")

    # Get active event for email context
    from app.models.event import Event
    event_result = await db.execute(
        select(Event).where(Event.is_active == True)
    )
    event = event_result.scalar_one_or_none()

    if not event:
        raise bad_request("No active event found. Cannot resend invitation without an active event.")

    # Queue invitation email with force=True to bypass 24-hour duplicate check
    from app.services.email_service import queue_invitation_email_for_user
    from app.services.invite_suppression_service import InvitationSuppressed, SUPPRESSED_MESSAGE
    try:
        queue_entry = await queue_invitation_email_for_user(
            user=participant,
            event=event,
            session=db,
            force=True  # Bypass 24-hour duplicate check for resends
        )
        await db.commit()

        logger.info(
            f"Resent invitation to participant {participant_id} ({participant.email}) "
            f"by user {current_user.id} ({current_user.email}) [queue_id: {queue_entry.id}]"
        )
    except InvitationSuppressed:
        raise conflict(SUPPRESSED_MESSAGE)
    except Exception as e:
        logger.error(f"Failed to queue resend invitation for participant {participant_id}: {str(e)}")
        raise server_error(f"Failed to queue invitation email: {str(e)}")

    # Audit log
    ip_address, user_agent = extract_client_metadata(request)
    audit_service = AuditService(db)
    await audit_service.log(
        action="RESEND_INVITATION",
        user_id=current_user.id,
        resource_type="USER",
        resource_id=participant_id,
        details={
            "target_user_id": participant_id,
            "target_email": participant.email,
            "event_id": event.id,
            "event_name": event.name
        },
        ip_address=ip_address,
        user_agent=user_agent
    )

    return {
        "success": True,
        "message": f"Invitation email queued for {participant.email}",
        "queue_id": queue_entry.id,
        "confirmation_code_updated": True
    }


@router.post("/participants/{participant_id}/reset-workflow")
async def reset_participant_workflow(
    participant_id: int,
    reset_event_participation: bool = True,
    reset_credentials: bool = False,
    request: Request = None,
    current_user: User = Depends(require_permission("admin.manage_users")),
    service: ParticipantService = Depends(get_participant_service),
    db: AsyncSession = Depends(get_db)
):
    """
    Reset workflow state for a participant.

    This endpoint resets all workflow-related fields including:
    - Confirmation code and timestamps
    - Confirmed status (back to UNKNOWN)
    - Terms acceptance
    - All reminder timestamps
    - Password email timestamp
    - EventParticipation record for current event (optional)
    - Credentials for invitees only (optional) — sponsors/admins keep theirs across events

    Useful for:
    - Testing invitation flows
    - Re-inviting users for new event years
    - Recovering from workflow errors

    Requires admin role.
    """
    # Get the participant first
    participant = await service.get_participant(participant_id)
    if not participant:
        raise not_found("Participant")

    # Reset workflow state
    participant = await service.reset_workflow_state(
        participant_id=participant_id,
        reset_event_participation=reset_event_participation,
        reset_credentials=reset_credentials
    )

    # Audit log
    from app.api.utils.request import extract_client_metadata
    audit_service = AuditService(db)
    ip_address, user_agent = extract_client_metadata(request)

    await audit_service.log(
        action="RESET_WORKFLOW",
        user_id=current_user.id,
        resource_type="USER",
        resource_id=participant_id,
        details={
            "target_user_id": participant_id,
            "target_email": participant.email,
            "reset_event_participation": reset_event_participation,
            "reset_credentials": reset_credentials
        },
        ip_address=ip_address,
        user_agent=user_agent
    )

    return {
        "success": True,
        "message": f"Workflow state reset for {participant.email}",
        "new_confirmation_code": participant.confirmation_code,
        "reset_event_participation": reset_event_participation,
        "reset_credentials": reset_credentials,
        "credentials_cleared": reset_credentials and participant.role == "invitee"
    }


@router.post("/participants/bulk-reset-workflow")
async def bulk_reset_participant_workflows(
    reset_event_participation: bool = Query(True, description="Delete EventParticipation for current event"),
    reset_credentials: bool = Query(False, description="Clear invitee credentials (sponsors/admins unaffected)"),
    roles: str = Query("invitee,sponsor", description="Comma-separated roles to reset"),
    user_ids: Optional[str] = Query(None, description="Comma-separated user IDs (omit for all matching users)"),
    request: Request = None,
    current_user: User = Depends(require_permission("admin.manage_users")),
    service: ParticipantService = Depends(get_participant_service),
    db: AsyncSession = Depends(get_db)
):
    """
    Bulk reset workflow state for multiple participants.

    Resets confirmation status, terms, reminders, and email timestamps for all
    active users matching the role filter. Used to prepare users for a new event year.

    Admins are never affected by bulk reset.
    """
    role_list = [r.strip() for r in roles.split(",") if r.strip()]
    id_list = None
    if user_ids:
        try:
            id_list = [int(id.strip()) for id in user_ids.split(",") if id.strip()]
        except ValueError:
            raise bad_request("Invalid user_ids format — must be comma-separated integers")

    result = await service.bulk_reset_workflow_state(
        reset_event_participation=reset_event_participation,
        reset_credentials=reset_credentials,
        roles=role_list,
        user_ids=id_list
    )

    # Audit log
    from app.api.utils.request import extract_client_metadata
    audit_service = AuditService(db)
    ip_address, user_agent = extract_client_metadata(request)

    await audit_service.log(
        action="BULK_RESET_WORKFLOW",
        user_id=current_user.id,
        resource_type="USER",
        details={
            "affected_count": result["affected_count"],
            "breakdown": result["breakdown"],
            "reset_event_participation": reset_event_participation,
            "reset_credentials": reset_credentials,
            "roles": role_list,
            "user_ids": id_list
        },
        ip_address=ip_address,
        user_agent=user_agent
    )

    breakdown_str = ", ".join(f"{count} {role}s" for role, count in result["breakdown"].items())
    return {
        "success": True,
        "message": f"Workflow state reset for {result['affected_count']} users ({breakdown_str})",
        "affected_count": result["affected_count"],
        "breakdown": result["breakdown"],
        "reset_event_participation": reset_event_participation,
        "reset_credentials": reset_credentials
    }


# ============== Admin-only Role and Sponsor Management ==============

@router.get("/sponsors", response_model=List[ParticipantResponse])
async def list_sponsors(
    current_user: User = Depends(require_permission("participants.view_all")),
    service: ParticipantService = Depends(get_participant_service),
    db: AsyncSession = Depends(get_db)
):
    """
    List all users who can be sponsors (admins and sponsors).

    Requires admin role.
    """
    sponsors = await service.list_sponsors()
    items = []
    for s in sponsors:
        item = await build_participant_response(s, db)
        items.append(item)
    return items


@router.put("/participants/{participant_id}/role")
async def update_participant_role(
    participant_id: int,
    data: RoleUpdateRequest,
    request: Request,
    current_user: User = Depends(require_permission("participants.edit", "participants.view_all")),
    service: ParticipantService = Depends(get_participant_service),
    db: AsyncSession = Depends(get_db)
):
    """
    Update a participant's role.

    Requires admin role.
    """
    if data.participant_id != participant_id:
        raise bad_request("Participant ID in URL does not match request body")

    # Get current role before updating
    old_participant = await service.get_participant(participant_id)
    if not old_participant:
        raise not_found("Participant")
    old_role = old_participant.role

    # Block elevation to admin if user has event participation history
    if data.role.value == UserRole.ADMIN.value and old_role != UserRole.ADMIN.value:
        from app.models.event import EventParticipation
        ep_count_result = await db.execute(
            select(func.count(EventParticipation.id))
            .where(EventParticipation.user_id == participant_id)
        )
        ep_count = ep_count_result.scalar() or 0
        if ep_count > 0:
            raise bad_request(
                f"Cannot elevate {old_participant.email} to admin — they have participation "
                f"history ({ep_count} event(s)). Create a separate admin account instead."
            )

    participant = await service.update_role(participant_id, data.role.value)
    if not participant:
        raise not_found("Participant")

    # Audit log
    ip_address, user_agent = extract_client_metadata(request)
    audit_service = AuditService(db)
    await audit_service.log_role_change(
        user_id=current_user.id,
        target_user_id=participant_id,
        old_role=old_role,
        new_role=data.role.value,
        ip_address=ip_address,
        user_agent=user_agent
    )

    return await build_participant_response(participant, db)


@router.put("/participants/{participant_id}/sponsor")
async def assign_participant_sponsor(
    participant_id: int,
    data: SponsorAssignRequest,
    current_user: User = Depends(require_permission("participants.edit", "participants.view_all")),
    service: ParticipantService = Depends(get_participant_service),
    db: AsyncSession = Depends(get_db)
):
    """
    Assign a sponsor to a participant. Admin-level only.

    Sponsorship decides who may edit a participant, so a caller who could
    reassign it could grant themselves edit rights over any account. Requires
    participants.view_all.
    """
    if data.participant_id != participant_id:
        raise bad_request("Participant ID in URL does not match request body")

    # Verify sponsor exists and has appropriate role
    sponsor = await service.get_sponsor(data.sponsor_id)
    if not sponsor:
        raise bad_request("Invalid sponsor ID. User must have admin or sponsor role.")

    participant = await service.assign_sponsor(participant_id, data.sponsor_id)
    if not participant:
        raise not_found("Participant")

    return await build_participant_response(participant, db)


# ============== Sponsor's Own Participants ==============

@router.get("/my-participants", response_model=MySponsoredParticipantsResponse)
async def get_my_sponsored_participants(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=100, description="Items per page"),
    current_user: User = Depends(get_current_active_user),
    service: ParticipantService = Depends(get_participant_service),
    db: AsyncSession = Depends(get_db)
):
    """
    Get participants sponsored by the current user.

    For sponsors to view only their sponsored participants.
    """
    participants, total = await service.get_sponsored_participants(
        sponsor_id=current_user.id,
        page=page,
        page_size=page_size
    )

    items = []
    for p in participants:
        item = await build_participant_response(p, db)
        items.append(item)

    return MySponsoredParticipantsResponse(
        items=items,
        total=total
    )


# ============== Audit Log Viewing ==============

@router.get("/audit-logs", response_model=AuditLogListResponse)
async def list_audit_logs(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=100, description="Items per page"),
    action: Optional[str] = Query(None, description="Filter by action type"),
    user_id: Optional[int] = Query(None, description="Filter by user ID"),
    resource_type: Optional[str] = Query(None, description="Filter by resource type"),
    start_date: Optional[datetime] = Query(None, description="Start date filter"),
    end_date: Optional[datetime] = Query(None, description="End date filter"),
    current_user: User = Depends(require_permission("admin.view_audit_log")),
    db: AsyncSession = Depends(get_db)
):
    """
    List audit logs with filtering and pagination.

    Requires admin role.
    """
    # Build base query
    query = select(AuditLog).order_by(AuditLog.created_at.desc())
    count_query = select(func.count(AuditLog.id))

    # Apply filters
    if action:
        query = query.where(AuditLog.action == action)
        count_query = count_query.where(AuditLog.action == action)

    if user_id:
        query = query.where(AuditLog.user_id == user_id)
        count_query = count_query.where(AuditLog.user_id == user_id)

    if resource_type:
        query = query.where(AuditLog.resource_type == resource_type)
        count_query = count_query.where(AuditLog.resource_type == resource_type)

    if start_date:
        query = query.where(AuditLog.created_at >= start_date)
        count_query = count_query.where(AuditLog.created_at >= start_date)

    if end_date:
        query = query.where(AuditLog.created_at <= end_date)
        count_query = count_query.where(AuditLog.created_at <= end_date)

    # Get total count
    total_result = await db.execute(count_query)
    total = total_result.scalar()

    # Apply pagination
    offset, _ = calculate_pagination(total, page, page_size)
    query = query.offset(offset).limit(page_size)

    # Execute query
    result = await db.execute(query)
    audit_logs = result.scalars().all()

    # Build responses with user info
    items = []
    for log in audit_logs:
        # Prefer snapshot fields; fall back to live user lookup for older logs
        user_email = log.user_email
        user_name = log.user_name
        if not user_email and log.user_id:
            user_result = await db.execute(
                select(User).where(User.id == log.user_id)
            )
            user = user_result.scalar_one_or_none()
            if user:
                user_email = user.email
                user_name = f"{user.first_name} {user.last_name}"

        item = AuditLogResponse(
            id=log.id,
            user_id=log.user_id,
            action=log.action,
            resource_type=log.resource_type,
            resource_id=log.resource_id,
            details=log.details,
            ip_address=log.ip_address,
            user_agent=log.user_agent,
            created_at=log.created_at,
            user_email=user_email,
            user_name=user_name
        )
        items.append(item)

    _, total_pages = calculate_pagination(total, page, page_size)

    return AuditLogListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages
    )


@router.get("/audit-logs/stats", response_model=AuditLogStats)
async def get_audit_log_stats(
    current_user: User = Depends(require_permission("admin.view_audit_log")),
    db: AsyncSession = Depends(get_db)
):
    """
    Get audit log statistics.

    Requires admin role.
    """
    # Total events
    total_result = await db.execute(select(func.count(AuditLog.id)))
    total_events = total_result.scalar() or 0

    # Count by action type
    login_result = await db.execute(
        select(func.count(AuditLog.id)).where(AuditLog.action == "LOGIN_SUCCESS")
    )
    login_count = login_result.scalar() or 0

    logout_result = await db.execute(
        select(func.count(AuditLog.id)).where(AuditLog.action == "LOGOUT")
    )
    logout_count = logout_result.scalar() or 0

    user_create_result = await db.execute(
        select(func.count(AuditLog.id)).where(AuditLog.action == "USER_CREATE")
    )
    user_create_count = user_create_result.scalar() or 0

    user_update_result = await db.execute(
        select(func.count(AuditLog.id)).where(AuditLog.action == "USER_UPDATE")
    )
    user_update_count = user_update_result.scalar() or 0

    user_delete_result = await db.execute(
        select(func.count(AuditLog.id)).where(AuditLog.action == "USER_DELETE")
    )
    user_delete_count = user_delete_result.scalar() or 0

    role_change_result = await db.execute(
        select(func.count(AuditLog.id)).where(AuditLog.action == "ROLE_CHANGE")
    )
    role_change_count = role_change_result.scalar() or 0

    password_reset_result = await db.execute(
        select(func.count(AuditLog.id)).where(AuditLog.action == "PASSWORD_RESET")
    )
    password_reset_count = password_reset_result.scalar() or 0

    # VPN request statistics
    vpn_success_result = await db.execute(
        select(func.count(AuditLog.id)).where(AuditLog.action == "VPN_REQUEST_SUCCESS")
    )
    vpn_request_success_count = vpn_success_result.scalar() or 0

    vpn_failed_result = await db.execute(
        select(func.count(AuditLog.id)).where(AuditLog.action == "VPN_REQUEST_FAILED")
    )
    vpn_request_failed_count = vpn_failed_result.scalar() or 0

    vpn_rate_limited_result = await db.execute(
        select(func.count(AuditLog.id)).where(AuditLog.action == "VPN_REQUEST_RATE_LIMITED")
    )
    vpn_request_rate_limited_count = vpn_rate_limited_result.scalar() or 0

    # Recent 24h
    twenty_four_hours_ago = datetime.now(timezone.utc) - timedelta(hours=24)
    recent_result = await db.execute(
        select(func.count(AuditLog.id)).where(AuditLog.created_at >= twenty_four_hours_ago)
    )
    recent_24h = recent_result.scalar() or 0

    return AuditLogStats(
        total_events=total_events,
        login_count=login_count,
        logout_count=logout_count,
        user_create_count=user_create_count,
        user_update_count=user_update_count,
        user_delete_count=user_delete_count,
        role_change_count=role_change_count,
        password_reset_count=password_reset_count,
        vpn_request_success_count=vpn_request_success_count,
        vpn_request_failed_count=vpn_request_failed_count,
        vpn_request_rate_limited_count=vpn_request_rate_limited_count,
        recent_24h=recent_24h
    )


# ============== Email Queue Management ==============

@router.get("/email-queue")
async def list_email_queue(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=100, description="Items per page"),
    status: Optional[str] = Query(None, description="Filter by status"),
    exclude_status: Optional[str] = Query(None, description="Exclude specific status"),
    since: Optional[str] = Query(None, description="Filter by created/updated since (ISO datetime)"),
    template_name: Optional[str] = Query(None, description="Filter by template"),
    current_user: User = Depends(require_permission("email.manage_queue")),
    db: AsyncSession = Depends(get_db)
):
    """
    List email queue items with filtering and pagination.

    Requires admin role.
    """
    from datetime import datetime
    from sqlalchemy import or_

    # Build query
    query = select(EmailQueue).order_by(
        EmailQueue.priority.asc(),
        EmailQueue.created_at.asc()
    )
    count_query = select(func.count(EmailQueue.id))

    # Apply filters
    if status:
        query = query.where(EmailQueue.status == status)
        count_query = count_query.where(EmailQueue.status == status)

    if exclude_status:
        query = query.where(EmailQueue.status != exclude_status)
        count_query = count_query.where(EmailQueue.status != exclude_status)

    if since:
        try:
            since_dt = datetime.fromisoformat(since.replace('Z', '+00:00'))
            # Check any relevant timestamp (created, sent, or processed)
            # This ensures "recent activity" shows emails processed recently,
            # not just emails created recently
            since_filter = or_(
                EmailQueue.created_at >= since_dt,
                EmailQueue.sent_at >= since_dt,
                EmailQueue.processed_at >= since_dt
            )
            query = query.where(since_filter)
            count_query = count_query.where(since_filter)
        except ValueError:
            pass  # Ignore invalid datetime

    if template_name:
        query = query.where(EmailQueue.template_name == template_name)
        count_query = count_query.where(EmailQueue.template_name == template_name)

    # Get total count
    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    # Apply pagination
    offset, total_pages = calculate_pagination(total, page, page_size)
    query = query.offset(offset).limit(page_size)

    # Execute query
    result = await db.execute(query)
    queue_items = result.scalars().all()

    # Build response
    items = []
    for item in queue_items:
        items.append({
            "id": item.id,
            "user_id": item.user_id,
            "template_name": item.template_name,
            "recipient_email": item.recipient_email,
            "recipient_name": item.recipient_name,
            "priority": item.priority,
            "status": item.status,
            "attempts": item.attempts,
            "max_attempts": item.max_attempts,
            "created_at": item.created_at,
            "scheduled_for": item.scheduled_for,
            "sent_at": item.sent_at,
            "processed_at": item.processed_at,
            "batch_id": item.batch_id,
            "processed_by": item.processed_by,
            "error_message": item.error_message
        })

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages
    }


@router.get("/email-queue/stats")
async def get_email_queue_stats(
    current_user: User = Depends(require_permission("email.manage_queue")),
    db: AsyncSession = Depends(get_db)
):
    """
    Get email queue statistics.

    Requires admin role.
    """
    queue_service = EmailQueueService(db)
    stats = await queue_service.get_queue_stats()

    return stats


@router.post("/email-queue/process-batch")
async def process_email_batch_manually(
    batch_size: int = Query(50, ge=1, le=100, description="Batch size"),
    current_user: User = Depends(require_permission("email.manage_queue")),
    db: AsyncSession = Depends(get_db)
):
    """
    Manually trigger batch email processing.

    Requires admin role.
    """
    queue_service = EmailQueueService(db)

    batch_log = await queue_service.process_batch(
        batch_size=batch_size,
        worker_id=f"manual_{current_user.id}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
    )

    return {
        "success": True,
        "batch_id": batch_log.batch_id,
        "total_sent": batch_log.total_sent,
        "total_failed": batch_log.total_failed,
        "duration_seconds": batch_log.duration_seconds
    }


@router.delete("/email-queue/{email_id}")
async def cancel_queued_email(
    email_id: int,
    current_user: User = Depends(require_permission("email.manage_queue")),
    db: AsyncSession = Depends(get_db)
):
    """
    Cancel a pending email in the queue.

    Requires admin role.
    """
    queue_service = EmailQueueService(db)
    success = await queue_service.cancel_email(email_id)

    if not success:
        raise not_found("Email", email_id)

    return {"success": True, "message": "Email cancelled successfully"}


@router.post("/email-queue/bulk-cancel")
async def bulk_cancel_queued_emails(
    data: dict,
    current_user: User = Depends(require_permission("email.manage_queue")),
    db: AsyncSession = Depends(get_db)
):
    """
    Bulk cancel pending emails in the queue.

    Requires admin role.
    """
    email_ids = data.get("email_ids", [])
    if not email_ids:
        return {"success": False, "message": "No email IDs provided", "affected_count": 0, "failed_ids": []}

    queue_service = EmailQueueService(db)
    affected_count, failed_ids = await queue_service.bulk_cancel_emails(email_ids)

    audit_service = AuditService(db)
    await audit_service.log(
        action="BULK_CANCEL_QUEUED_EMAILS",
        user_id=current_user.id,
        details={"requested": len(email_ids), "cancelled": affected_count, "failed_ids": failed_ids},
    )

    message = f"Cancelled {affected_count} of {len(email_ids)} emails"
    if failed_ids:
        message += f" ({len(failed_ids)} were not pending)"

    return {"success": True, "message": message, "affected_count": affected_count, "failed_ids": failed_ids}


@router.get("/email-batch-logs")
async def list_email_batch_logs(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    current_user: User = Depends(require_permission("email.manage_queue")),
    db: AsyncSession = Depends(get_db)
):
    """
    List email batch processing logs.

    Requires admin role.
    """
    # Build query
    query = select(EmailBatchLog).order_by(EmailBatchLog.started_at.desc())

    # Get total count
    count_result = await db.execute(select(func.count(EmailBatchLog.id)))
    total = count_result.scalar() or 0

    # Apply pagination
    offset, total_pages = calculate_pagination(total, page, page_size)
    query = query.offset(offset).limit(page_size)

    # Execute query
    result = await db.execute(query)
    batch_logs = result.scalars().all()

    # Build response
    items = []
    for log in batch_logs:
        items.append({
            "id": log.id,
            "batch_id": log.batch_id,
            "batch_size": log.batch_size,
            "total_processed": log.total_processed,
            "total_sent": log.total_sent,
            "total_failed": log.total_failed,
            "started_at": log.started_at,
            "completed_at": log.completed_at,
            "duration_seconds": log.duration_seconds,
            "processed_by": log.processed_by,
            "error_message": log.error_message
        })

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages
    }


# ============== Scheduler Management ==============

@router.get("/scheduler/jobs")
async def list_scheduler_jobs(
    current_user: User = Depends(require_permission("scheduler.view"))
):
    """
    List all scheduled jobs with their next run times.

    Requires admin role.
    """
    from app.tasks.scheduler import list_jobs

    jobs = list_jobs()

    return {
        "jobs": jobs,
        "total": len(jobs)
    }


@router.get("/scheduler/status")
async def get_scheduler_status(
    current_user: User = Depends(require_permission("scheduler.view")),
    db: AsyncSession = Depends(get_db)
):
    """
    Get overall scheduler health and status from background worker.

    Requires admin role.

    The background worker updates its status in the database every 60 seconds.
    This endpoint reads that status.
    """
    from app.models.scheduler_status import SchedulerStatus
    from datetime import datetime, timezone, timedelta

    # Get latest status from database
    result = await db.execute(
        select(SchedulerStatus).where(SchedulerStatus.service_name == "web-service")
    )
    status = result.scalar_one_or_none()

    if not status:
        # Scheduler hasn't started yet or hasn't written status
        return {
            "running": False,
            "total_jobs": 0,
            "jobs": [],
            "last_heartbeat": None,
            "healthy": False,
            "message": "Scheduler has not reported status yet. It may still be starting up."
        }

    # Check if heartbeat is recent (within last 2 minutes)
    now = datetime.now(timezone.utc)
    heartbeat_age = now - status.last_heartbeat
    is_healthy = heartbeat_age < timedelta(minutes=2)

    return {
        "running": status.is_running,
        "total_jobs": len(status.jobs),
        "jobs": status.jobs,
        "last_heartbeat": status.last_heartbeat.isoformat(),
        "heartbeat_age_seconds": heartbeat_age.total_seconds(),
        "healthy": is_healthy,
        "message": "Healthy" if is_healthy else f"Warning: Last heartbeat was {int(heartbeat_age.total_seconds())} seconds ago"
    }


@router.get("/scheduler/instance-sync-status")
async def get_instance_sync_status(
    current_user: User = Depends(require_permission("scheduler.view")),
):
    """Get instance sync scheduler status and statistics."""
    from app.services.instance_sync_scheduler import get_scheduler as get_instance_scheduler
    instance_scheduler = get_instance_scheduler()

    return {
        "scheduler_initialized": instance_scheduler.scheduler is not None,
        "scheduler_running": instance_scheduler.scheduler.running if instance_scheduler.scheduler else False,
        "stats": instance_scheduler.get_stats(),
        "jobs": [
            {
                "id": job.id,
                "name": job.name,
                "next_run": str(job.next_run_time) if job.next_run_time else None
            }
            for job in (instance_scheduler.scheduler.get_jobs() if instance_scheduler.scheduler else [])
        ]
    }


# ============== Reminder Testing ==============

@router.post("/reminders/trigger")
async def trigger_reminders(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("participants.invite")),
    stage: Optional[int] = Query(None, description="Reminder stage (1, 2, or 3). Omit for all stages."),
    user_ids: Optional[str] = Query(None, description="Comma-separated user IDs to target. Omit for all eligible."),
    force: bool = Query(False, description="Re-send even if reminder was already sent for this stage."),
    dry_run: bool = Query(False, description="Preview eligible users without actually queuing emails."),
    skip_checks: bool = Query(False, description="Skip confirmation_sent_at and participation status checks (testing only)."),
):
    """
    Manually trigger reminder processing, bypassing all date/time checks.

    Useful for testing reminder workflows without waiting for the configured
    timeframes (days-after-invite, min-days-before-event, etc.).

    The only checks that remain (unless skip_checks=true):
    - User must have confirmation_sent_at set (was actually invited)
    - User's participation status must be INVITED or NO_RESPONSE
    - User must be active
    - Unless force=true, skips users who already received this reminder stage

    Requires admin role.
    """
    from app.models.event import Event, EventParticipation, ParticipationStatus
    from app.tasks.invitation_reminders import queue_reminders
    from sqlalchemy import and_
    from datetime import datetime, timezone

    # Validate stage
    if stage is not None and stage not in (1, 2, 3):
        raise bad_request("Stage must be 1, 2, or 3")

    # Get active event
    event_result = await db.execute(
        select(Event).where(Event.is_active == True).order_by(Event.year.desc())
    )
    event = event_result.scalar_one_or_none()
    if not event:
        raise not_found("No active event found")

    now = datetime.now(timezone.utc)
    if event.start_date:
        import datetime as dt_mod
        if isinstance(event.start_date, datetime):
            event_start_utc = event.start_date if event.start_date.tzinfo else event.start_date.replace(tzinfo=timezone.utc)
        elif isinstance(event.start_date, dt_mod.date):
            event_start_utc = datetime.combine(event.start_date, datetime.min.time(), tzinfo=timezone.utc)
        else:
            event_start_utc = now
    else:
        event_start_utc = now
    days_until_event = (event_start_utc - now).days

    stages_to_run = [stage] if stage else [1, 2, 3]
    target_user_ids = [int(uid.strip()) for uid in user_ids.split(",") if uid.strip()] if user_ids else None

    results = {}

    for s in stages_to_run:
        # Build query
        conditions = [
            EventParticipation.event_id == event.id,
            User.is_active == True,
        ]

        # Unless skip_checks, require invitation status and confirmation_sent_at
        if not skip_checks:
            conditions.extend([
                EventParticipation.status.in_([
                    ParticipationStatus.INVITED.value,
                    ParticipationStatus.NO_RESPONSE.value,
                ]),
                User.confirmation_sent_at.isnot(None),
            ])

        # Unless force, skip users who already got this stage
        if not force:
            if s == 1:
                conditions.append(User.reminder_1_sent_at.is_(None))
            elif s == 2:
                conditions.append(User.reminder_2_sent_at.is_(None))
            elif s == 3:
                conditions.append(User.reminder_3_sent_at.is_(None))

        # Filter to specific users if requested
        if target_user_ids:
            conditions.append(User.id.in_(target_user_ids))

        result = await db.execute(
            select(User)
            .join(EventParticipation, and_(
                EventParticipation.user_id == User.id,
                EventParticipation.event_id == event.id,
            ))
            .where(and_(*conditions))
        )
        users = result.scalars().all()

        # Test mode filtering
        if event.test_mode:
            users = [u for u in users if u.is_sponsor_role]

        stage_key = f"stage_{s}"
        template_map = {1: "invite_reminder_1", 2: "invite_reminder_2", 3: "invite_reminder_final"}

        if dry_run:
            results[stage_key] = {
                "eligible_count": len(users),
                "users": [{"id": u.id, "email": u.email, "name": f"{u.first_name} {u.last_name}"} for u in users],
                "would_send": len(users) > 0,
            }
        else:
            if users:
                await queue_reminders(
                    session=db,
                    users=users,
                    event=event,
                    stage=s,
                    template_name=template_map[s],
                    days_until_event=max(days_until_event, 0),
                )
            results[stage_key] = {
                "queued": len(users),
                "users": [{"id": u.id, "email": u.email} for u in users],
            }

    logger.info(
        f"Manual reminder trigger by {current_user.email}: "
        f"stages={stages_to_run}, force={force}, dry_run={dry_run}, skip_checks={skip_checks}, results={results}"
    )

    return {
        "event": event.name,
        "test_mode": event.test_mode,
        "days_until_event": days_until_event,
        "dry_run": dry_run,
        "force": force,
        "results": results,
    }


# =============================================================================
# Event Lifecycle Management Endpoints
# =============================================================================

@router.get("/event/current")
async def get_current_event(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("events.view"))
):
    """Get current event configuration."""
    from app.services.event_service import EventService

    event_service = EventService(db)
    event = await event_service.get_current_event()

    if not event:
        return {"event": None}

    return {"event": _build_event_dict(event)}


@router.post("/event/toggle-active")
async def toggle_event_active(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("events.edit"))
):
    """Toggle event active status - ADMIN ONLY."""
    from app.services.event_service import EventService

    if current_user.role != UserRole.ADMIN.value:
        raise forbidden("Only administrators can toggle event status")

    event_service = EventService(db)
    event = await event_service.get_current_event()

    if not event:
        raise not_found("No event configured")

    event.is_active = not event.is_active
    await db.commit()

    return {
        "success": True,
        "is_active": event.is_active,
        "message": f"Event {'activated' if event.is_active else 'deactivated'}"
    }


def _build_event_dict(event):
    """Helper to build event response dictionary."""
    return {
        "id": event.id,
        "year": event.year,
        "name": event.name,
        "is_active": event.is_active,
        "is_archived": event.is_archived,
        "archived_at": event.archived_at.isoformat() if event.archived_at else None,
        "registration_open": event.registration_open,
        "registration_opens": event.registration_opens.isoformat() if event.registration_opens else None,
        "registration_closes": event.registration_closes.isoformat() if event.registration_closes else None,
        "vpn_available": event.vpn_available,
        "test_mode": event.test_mode,
        "start_date": event.start_date.isoformat() if event.start_date else None,
        "end_date": event.end_date.isoformat() if event.end_date else None,
        "event_time": event.event_time,
        "event_location": event.event_location,
        "terms_version": event.terms_version,
        "terms_content": event.terms_content,
        "max_participants": event.max_participants,
        "confirmation_expires_days": event.confirmation_expires_days,
        "ssh_public_key": event.ssh_public_key,
        "ssh_private_key": _event_private_key_for_admin(event),
        "discord_channel_id": event.discord_channel_id,
        "created_at": event.created_at.isoformat() if event.created_at else None,
        "updated_at": event.updated_at.isoformat() if event.updated_at else None
    }


@router.get("/events")
async def list_events(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("events.view")),
    include_archived: bool = Query(False, description="Include archived events")
):
    """List all events."""
    from app.services.event_service import EventService

    service = EventService(db)
    events = await service.list_events(include_archived=include_archived)

    return {
        "events": [_build_event_dict(event) for event in events]
    }


@router.post("/events")
async def create_event(
    data: dict,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("events.create"))
):
    """Create a new event."""
    from app.services.event_service import EventService
    from datetime import datetime as dt

    if current_user.role != UserRole.ADMIN.value:
        raise forbidden("Only administrators can create events")

    service = EventService(db)

    # Check if a non-archived event for this year already exists
    existing = await service.get_active_event_by_year(data.get("year"))
    if existing:
        raise bad_request(f"A non-archived event for year {data.get('year')} already exists")

    # Auto-generate slug from name if not provided
    from app.models.event import generate_slug
    slug = data.get("slug") or generate_slug(data["name"])
    existing_slug = await service.get_event_by_slug(slug)
    if existing_slug:
        raise bad_request(f"An event with slug '{slug}' already exists. Please choose a different name or provide a custom slug.")

    # Parse dates if provided
    start_date = None
    end_date = None
    if data.get("start_date"):
        start_date = dt.fromisoformat(data["start_date"].replace("Z", "+00:00")).date()
    if data.get("end_date"):
        end_date = dt.fromisoformat(data["end_date"].replace("Z", "+00:00")).date()

    # Create event using service
    event = await service.create_event(
        year=data["year"],
        name=data["name"],
        slug=slug,
        start_date=start_date,
        end_date=end_date,
        event_time=data.get("event_time"),
        event_location=data.get("event_location"),
        is_active=data.get("is_active", False),
        registration_open=data.get("registration_open", False),
        terms_version=data.get("terms_version"),
        terms_content=data.get("terms_content"),
        max_participants=data.get("max_participants"),
        confirmation_expires_days=data.get("confirmation_expires_days", 30)
    )

    # Audit log
    ip_address, user_agent = extract_client_metadata(request)
    audit_service = AuditService(db)
    await audit_service.log_event_create(
        user_id=current_user.id,
        event_id=event.id,
        details={"year": event.year, "name": event.name},
        ip_address=ip_address,
        user_agent=user_agent
    )

    return {
        "success": True,
        "event": {
            "id": event.id,
            "year": event.year,
            "name": event.name
        }
    }


@router.get("/events/{event_id}")
async def get_event(
    event_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("events.view"))
):
    """Get event details."""
    from app.services.event_service import EventService

    service = EventService(db)
    event = await service.get_event(event_id)

    if not event:
        raise not_found("Event")

    return {"event": _build_event_dict(event)}


@router.put("/events/{event_id}")
async def update_event(
    event_id: int,
    data: dict,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("events.edit"))
):
    """Update event details."""
    from app.services.event_service import EventService
    from datetime import datetime as dt

    if current_user.role != UserRole.ADMIN.value:
        raise forbidden("Only administrators can update events")

    service = EventService(db)
    event = await service.get_event(event_id)

    if not event:
        raise not_found("Event")

    # Track changes for audit and workflow triggers
    changes = {}
    update_data = {}

    # Helper to make values JSON-serializable
    def make_json_serializable(value):
        """Convert Python objects to JSON-serializable format."""
        if value is None:
            return None
        if isinstance(value, (datetime, date)):
            return value.isoformat()
        if isinstance(value, (str, int, float, bool)):
            return value
        return str(value)

    # Helper to track and stage field updates
    def track_field(field_name, new_value, parse_fn=None):
        old_value = getattr(event, field_name)
        parsed_value = parse_fn(new_value) if parse_fn and new_value else new_value
        if parsed_value != old_value:
            # For audit log display (strings)
            old_str = str(old_value) if old_value is not None else None
            new_str = str(parsed_value) if parsed_value is not None else None
            if field_name == "terms_content":
                changes[field_name] = {"old": "...", "new": "...", "old_value": "...", "new_value": "..."}
            else:
                # Store both string (for audit) and actual value (for trigger checks)
                # Ensure values are JSON-serializable
                changes[field_name] = {
                    "old": old_str,
                    "new": new_str,
                    "old_value": make_json_serializable(old_value),
                    "new_value": make_json_serializable(parsed_value)
                }
            update_data[field_name] = parsed_value

    # Date parser
    def parse_date(date_str):
        return dt.fromisoformat(date_str.replace("Z", "+00:00")).date() if date_str else None

    # Track all potential field updates
    if "name" in data:
        track_field("name", data["name"])
    if "start_date" in data:
        track_field("start_date", data["start_date"], parse_date)
    if "end_date" in data:
        track_field("end_date", data["end_date"], parse_date)
    if "event_time" in data:
        track_field("event_time", data["event_time"])
    if "event_location" in data:
        track_field("event_location", data["event_location"])
    if "registration_open" in data:
        track_field("registration_open", data["registration_open"])
    if "vpn_available" in data:
        track_field("vpn_available", data["vpn_available"])
    if "test_mode" in data:
        track_field("test_mode", data["test_mode"])
    if "terms_content" in data:
        track_field("terms_content", data["terms_content"])
    if "terms_version" in data:
        track_field("terms_version", data["terms_version"])
    if "max_participants" in data:
        track_field("max_participants", data["max_participants"])
    if "confirmation_expires_days" in data:
        track_field("confirmation_expires_days", data["confirmation_expires_days"])
    if "ssh_public_key" in data:
        track_field("ssh_public_key", data["ssh_public_key"])
    if "ssh_private_key" in data:
        # Stored encrypted (#149): compare against the decrypted PEM, store
        # ciphertext, and keep the key itself out of the change log.
        new_pem = data["ssh_private_key"] or None
        try:
            old_pem = event.get_ssh_private_key()
        except EncryptionError:
            old_pem = None  # unreadable: any submitted value replaces it
        if new_pem != old_pem:
            marker = "**REDACTED**"
            changes["ssh_private_key"] = {
                "old": marker if old_pem else None, "new": marker if new_pem else None,
                "old_value": marker if old_pem else None, "new_value": marker if new_pem else None,
            }
            update_data["ssh_private_key"] = encrypt_field(new_pem) if new_pem else None
    if "discord_channel_id" in data:
        track_field("discord_channel_id", data["discord_channel_id"])

    # Handle is_active separately (requires deactivating other events)
    if "is_active" in data and data["is_active"] != event.is_active:
        old_is_active = event.is_active
        new_is_active = data["is_active"]
        # Store both string (for audit) and actual value (for trigger checks)
        changes["is_active"] = {
            "old": str(old_is_active),
            "new": str(new_is_active),
            "old_value": make_json_serializable(old_is_active),
            "new_value": make_json_serializable(new_is_active)
        }
        if data["is_active"]:
            await service.deactivate_other_events(except_event_id=event_id)
        update_data["is_active"] = data["is_active"]

    # Apply all updates using service
    if update_data:
        event = await service.update_event(event_id, **update_data)

    # Check what changed that could trigger invitation workflow
    # Use old_value/new_value (actual types) instead of old/new (strings)
    became_active = changes.get("is_active", {}).get("new_value") is True and changes.get("is_active", {}).get("old_value") is False
    entered_test_mode = changes.get("test_mode", {}).get("new_value") is True and changes.get("test_mode", {}).get("old_value") is False
    exited_test_mode = changes.get("test_mode", {}).get("old_value") is True and changes.get("test_mode", {}).get("new_value") is False
    registration_opened = changes.get("registration_open", {}).get("new_value") is True and changes.get("registration_open", {}).get("old_value") is False

    logger.info(
        f"Event {event_id} update check: "
        f"became_active={became_active}, entered_test_mode={entered_test_mode}, "
        f"exited_test_mode={exited_test_mode}, registration_opened={registration_opened}, "
        f"is_active={event.is_active}, changes={list(changes.keys())}"
    )

    # Trigger invitation workflow if:
    # 1. Event became active (naturally active now)
    # 2. Event entered test mode AND is active
    # 3. Registration opened AND event is active
    # 4. Test mode was disabled AND event is active AND registration is open
    should_trigger = (
        became_active or
        (entered_test_mode and event.is_active) or
        (registration_opened and event.is_active) or
        (exited_test_mode and event.is_active and event.registration_open)
    )

    if should_trigger:
        logger.info(
            f"Triggering invitation email workflow for event {event.name} (ID: {event.id}) "
            f"[became_active={became_active}, entered_test_mode={entered_test_mode}, "
            f"exited_test_mode={exited_test_mode}, registration_opened={registration_opened}, "
            f"test_mode={event.test_mode}]"
        )
        from app.tasks.invitation_emails import schedule_invitation_emails
        schedule_invitation_emails(event.id, event.name, test_mode=event.test_mode)
        logger.info(
            f"Invitation email workflow scheduled for event {event.name} "
            f"[test_mode={event.test_mode}]"
        )

    # Audit log
    if changes:
        ip_address, user_agent = extract_client_metadata(request)
        audit_service = AuditService(db)
        await audit_service.log_event_update(
            user_id=current_user.id,
            event_id=event.id,
            changes=changes,
            ip_address=ip_address,
            user_agent=user_agent
        )

    # Activation sanity check: warn about unreset users
    response = {"success": True, "message": "Event updated successfully"}
    if became_active:
        stale_count_result = await db.execute(
            select(func.count(User.id))
            .where(User.role.in_([UserRole.INVITEE.value, UserRole.SPONSOR.value]))
            .where(User.is_active == True)
            .where(User.confirmation_sent_at.isnot(None))
        )
        stale_count = stale_count_result.scalar() or 0
        if stale_count > 0:
            response["warning"] = (
                f"{stale_count} users still have workflow state from a previous event. "
                f"Consider running a bulk workflow reset before opening registration."
            )

    return response


@router.post("/events/{event_id}/activate")
async def activate_event(
    event_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("events.edit"))
):
    """Set an event as the active event (deactivates all others)."""
    from app.services.event_service import EventService

    if current_user.role != UserRole.ADMIN.value:
        raise forbidden("Only administrators can activate events")

    service = EventService(db)
    event = await service.get_event(event_id)

    if not event:
        raise not_found("Event")

    if event.is_archived:
        raise bad_request("Cannot activate an archived event")

    from app.services.archive_job_service import event_is_archiving
    if await event_is_archiving(db, event_id):
        raise conflict("An archive is running for this event")

    # Deactivate all other events and activate this one
    await service.deactivate_other_events(except_event_id=event_id)
    event = await service.update_event(event_id, is_active=True)

    # Audit log
    ip_address, user_agent = extract_client_metadata(request)
    audit_service = AuditService(db)
    await audit_service.log_event_activate(
        user_id=current_user.id,
        event_id=event.id,
        ip_address=ip_address,
        user_agent=user_agent
    )

    # Activation sanity check: warn about unreset users
    response = {"success": True, "message": f"Event {event.year} activated"}
    stale_count_result = await db.execute(
        select(func.count(User.id))
        .where(User.role.in_([UserRole.INVITEE.value, UserRole.SPONSOR.value]))
        .where(User.is_active == True)
        .where(User.confirmation_sent_at.isnot(None))
    )
    stale_count = stale_count_result.scalar() or 0
    if stale_count > 0:
        response["warning"] = (
            f"{stale_count} users still have workflow state from a previous event. "
            f"Consider running a bulk workflow reset before opening registration."
        )

    return response


@router.get("/events/{event_id}/archive-preview")
async def archive_event_preview(
    event_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("events.edit"))
):
    """Dry-run the archive cascade and return per-step counts for the confirmation modal."""
    from app.services.event_service import EventService
    from app.services.event_archive_service import EventArchiveService

    if current_user.role != UserRole.ADMIN.value:
        raise forbidden("Only administrators can archive events")

    service = EventService(db)
    event = await service.get_event(event_id)
    if not event:
        raise not_found("Event")

    archive_service = EventArchiveService(db)
    counts = await archive_service.archive(event_id, dry_run=True)
    return {
        "event_id": event.id,
        "event_year": event.year,
        "counts": counts,
    }


@router.post("/events/{event_id}/archive", status_code=status.HTTP_202_ACCEPTED)
async def archive_event(
    event_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("events.edit"))
):
    """Start archiving an event in the background (see archive_job_service).

    Returns 202 with the job; poll GET /events/{id}/archive-jobs/latest for
    progress. Starting again after an interrupted or partial run resumes it
    (every cascade step is idempotent).
    """
    from app.services.event_service import EventService
    from app.services.archive_job_service import ArchiveInProgressError, start_archive_job

    if current_user.role != UserRole.ADMIN.value:
        raise forbidden("Only administrators can archive events")

    service = EventService(db)
    event = await service.get_event(event_id)

    if not event:
        raise not_found("Event")

    if event.is_active:
        raise bad_request("Cannot archive the active event. Deactivate it first.")

    ip_address, user_agent = extract_client_metadata(request)
    try:
        job = await start_archive_job(
            db, event_id, actor_user_id=current_user.id, ip_address=ip_address, user_agent=user_agent,
        )
    except ArchiveInProgressError as e:
        raise conflict(f"An archive is already running for this event (job {e.job.id})")

    return {
        "success": True,
        "message": f"Archiving event {event.year} started",
        "job": job.to_dict(),
    }


@router.get("/events/{event_id}/archive-jobs/latest")
async def get_latest_archive_job(
    event_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("events.edit"))
):
    """The event's most recent archive job (progress, counts, failures), or null."""
    from app.services.archive_job_service import get_latest_job

    if current_user.role != UserRole.ADMIN.value:
        raise forbidden("Only administrators can view archive jobs")
    job = await get_latest_job(db, event_id)
    return {"job": job.to_dict() if job else None}


@router.get("/archive-jobs/{job_id}")
async def get_archive_job(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("events.edit"))
):
    """One archive job by id."""
    from app.services.archive_job_service import get_job

    if current_user.role != UserRole.ADMIN.value:
        raise forbidden("Only administrators can view archive jobs")
    job = await get_job(db, job_id)
    if not job:
        raise not_found("Archive job")
    return {"job": job.to_dict()}


@router.post("/events/{event_id}/unarchive")
async def unarchive_event(
    event_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("events.edit"))
):
    """Unarchive an event. Flag-only; destroyed infrastructure is NOT restored."""
    from app.services.event_archive_service import EventArchiveService

    if current_user.role != UserRole.ADMIN.value:
        raise forbidden("Only administrators can unarchive events")

    from app.services.archive_job_service import event_is_archiving
    if await event_is_archiving(db, event_id):
        raise conflict("An archive is running for this event; wait for it to finish")

    ip_address, user_agent = extract_client_metadata(request)
    archive_service = EventArchiveService(db)
    try:
        event = await archive_service.unarchive(
            event_id,
            actor_user_id=current_user.id,
            ip_address=ip_address,
            user_agent=user_agent,
        )
    except ValueError as e:
        raise not_found("Event") from e

    return {
        "success": True,
        "message": f"Event {event.year} unarchived",
        "warning": (
            "Event unarchived. Infrastructure (instances, VPN credentials, "
            "TLS certificates, CA chains) was destroyed on archive and must "
            "be re-provisioned manually."
        ),
    }


# =============================================================================
# Email Workflow Management Endpoints
# =============================================================================

@router.get("/email-workflows")
async def list_workflows(
    enabled_only: bool = False,
    trigger_event: Optional[str] = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    current_user: User = Depends(require_permission("email.manage_workflows")),
    db: AsyncSession = Depends(get_db)
):
    """
    List all email workflows (admin only).

    Query Parameters:
    - enabled_only: Only return enabled workflows
    - trigger_event: Filter by trigger event
    - page: Page number
    - page_size: Items per page
    """
    from app.models.email_workflow import EmailWorkflow

    # Build query
    query = select(EmailWorkflow)

    if enabled_only:
        query = query.where(EmailWorkflow.is_enabled == True)

    if trigger_event:
        query = query.where(EmailWorkflow.trigger_event == trigger_event)

    query = query.order_by(EmailWorkflow.created_at.desc())

    # Count total
    count_query = select(func.count()).select_from(query.subquery())
    count_result = await db.execute(count_query)
    total = count_result.scalar() or 0

    # Apply pagination
    offset, total_pages = calculate_pagination(total, page, page_size)
    query = query.offset(offset).limit(page_size)

    # Execute query
    result = await db.execute(query)
    workflows = result.scalars().all()

    # Build response
    from app.schemas.workflow import WorkflowResponse
    items = [WorkflowResponse.model_validate(wf) for wf in workflows]

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages
    }


@router.get("/email-workflows/trigger-events")
async def get_trigger_events(
    current_user: User = Depends(require_permission("email.manage_workflows"))
):
    """Get available trigger events and their metadata."""
    from app.models.email_workflow import WorkflowTriggerEvent

    events = [
        # User Events
        {
            "event": WorkflowTriggerEvent.USER_CREATED,
            "display_name": "User Created",
            "description": "Triggered when a new participant user is created",
            "available_variables": ["first_name", "last_name", "email", "login_url"]
        },
        {
            "event": WorkflowTriggerEvent.ADMIN_CREATED,
            "display_name": "Admin Created",
            "description": "Triggered when a new admin account is created",
            "available_variables": ["first_name", "last_name", "email", "password", "login_url", "role", "role_label", "role_upper", "role_display", "a_or_an"]
        },
        {
            "event": WorkflowTriggerEvent.SPONSOR_CREATED,
            "display_name": "Sponsor Created",
            "description": "Triggered when a new sponsor account is created",
            "available_variables": ["first_name", "last_name", "email", "password", "login_url", "role", "role_label", "role_upper", "role_display", "a_or_an"]
        },
        {
            "event": WorkflowTriggerEvent.USER_CONFIRMED,
            "display_name": "User Confirmed",
            "description": "Triggered when a user confirms participation",
            "available_variables": ["first_name", "last_name", "email", "login_url", "event_name"]
        },
        {
            "event": WorkflowTriggerEvent.USER_ACTIVATED,
            "display_name": "User Activated",
            "description": "Triggered when a user account is activated",
            "available_variables": ["first_name", "last_name", "email", "login_url"]
        },
        {
            "event": WorkflowTriggerEvent.USER_DEACTIVATED,
            "display_name": "User Deactivated",
            "description": "Triggered when a user account is deactivated",
            "available_variables": ["first_name", "last_name", "email"]
        },

        # Credential Events
        {
            "event": WorkflowTriggerEvent.PASSWORD_RESET,
            "display_name": "Password Reset",
            "description": "Triggered when a password reset is requested",
            "available_variables": ["first_name", "last_name", "email", "reset_url", "reset_code"]
        },
        {
            "event": WorkflowTriggerEvent.VPN_ASSIGNED,
            "display_name": "VPN Assigned",
            "description": "Triggered when VPN credentials are assigned",
            "available_variables": ["first_name", "last_name", "email", "pandas_username", "pandas_password"]
        },

        # Event Participation
        {
            "event": WorkflowTriggerEvent.PARTICIPATION_CONFIRMED,
            "display_name": "Participation Confirmed",
            "description": "Triggered when a user confirms they will attend the event",
            "available_variables": ["first_name", "last_name", "email", "event_name", "event_date_range", "event_time", "event_location"]
        },
        {
            "event": WorkflowTriggerEvent.USER_DECLINED,
            "display_name": "Participation Declined",
            "description": "Triggered when a user declines their invitation. Can notify admins or sponsors.",
            "available_variables": ["first_name", "last_name", "email", "event_name", "decline_reason", "sponsor_first_name", "sponsor_last_name", "sponsor_name", "sponsor_email"]
        },
        {
            "event": WorkflowTriggerEvent.BULK_INVITE,
            "display_name": "Bulk Invite",
            "description": "Template used for bulk invitation emails sent to participants",
            "available_variables": ["first_name", "last_name", "email", "confirmation_url", "event_name", "event_date_range", "event_time", "event_location", "sponsor_first_name", "sponsor_last_name", "sponsor_name", "sponsor_email"]
        },
        {
            "event": WorkflowTriggerEvent.EVENT_REMINDER_1,
            "display_name": "Invitation Reminder — Stage 1",
            "description": "First follow-up sent ~7 days after initial invitation",
            "available_variables": ["first_name", "last_name", "email", "event_name", "event_date_range", "event_time", "event_location", "event_start_date", "days_until_event", "confirmation_url", "reminder_stage"]
        },
        {
            "event": WorkflowTriggerEvent.EVENT_REMINDER_2,
            "display_name": "Invitation Reminder — Stage 2",
            "description": "Second follow-up sent ~14 days after initial invitation",
            "available_variables": ["first_name", "last_name", "email", "event_name", "event_date_range", "event_time", "event_location", "event_start_date", "days_until_event", "confirmation_url", "reminder_stage"]
        },
        {
            "event": WorkflowTriggerEvent.EVENT_REMINDER_FINAL,
            "display_name": "Invitation Reminder — Final",
            "description": "Last-chance reminder sent ~3 days before event starts",
            "available_variables": ["first_name", "last_name", "email", "event_name", "event_date_range", "event_time", "event_location", "event_start_date", "days_until_event", "confirmation_url", "reminder_stage", "is_final_reminder"]
        },
        {
            "event": WorkflowTriggerEvent.EVENT_STARTED,
            "display_name": "Event Started",
            "description": "Triggered when the event officially begins",
            "available_variables": ["first_name", "last_name", "email", "event_name", "event_date_range", "event_time", "event_location", "login_url"]
        },
        {
            "event": WorkflowTriggerEvent.EVENT_ENDED,
            "display_name": "Event Ended",
            "description": "Triggered when the event concludes",
            "available_variables": ["first_name", "last_name", "email", "event_name", "survey_url"]
        },

        # Feedback
        {
            "event": WorkflowTriggerEvent.SURVEY_REQUEST,
            "display_name": "Survey Request",
            "description": "Triggered after event completion for feedback",
            "available_variables": ["first_name", "last_name", "email", "survey_url"]
        },

        # Admin Actions
        {
            "event": WorkflowTriggerEvent.CUSTOM_EMAIL,
            "display_name": "Custom Email",
            "description": "Used for ad-hoc custom emails sent by admins",
            "available_variables": ["first_name", "last_name", "email"]
        },
        {
            "event": WorkflowTriggerEvent.ACTION_ASSIGNED,
            "display_name": "Action Assigned (Generic)",
            "description": "Fallback trigger for custom or unknown action types",
            "available_variables": ["first_name", "last_name", "email", "action_title", "action_description", "action_url", "deadline", "event_name"]
        },

        # Per-Action-Type Triggers
        {
            "event": WorkflowTriggerEvent.ACTION_ASSIGNED_IN_PERSON_ATTENDANCE,
            "display_name": "Action: In-Person Attendance",
            "description": "Triggered when an in-person attendance confirmation is assigned",
            "available_variables": ["first_name", "last_name", "email", "action_title", "action_description", "action_url", "deadline", "event_name"]
        },
        {
            "event": WorkflowTriggerEvent.ACTION_ASSIGNED_SURVEY_COMPLETION,
            "display_name": "Action: Survey Completion",
            "description": "Triggered when a survey completion action is assigned",
            "available_variables": ["first_name", "last_name", "email", "action_title", "action_description", "action_url", "deadline", "event_name"]
        },
        {
            "event": WorkflowTriggerEvent.ACTION_ASSIGNED_ORIENTATION_RSVP,
            "display_name": "Action: Orientation RSVP",
            "description": "Triggered when an orientation RSVP action is assigned",
            "available_variables": ["first_name", "last_name", "email", "action_title", "action_description", "action_url", "deadline", "event_name"]
        },
        {
            "event": WorkflowTriggerEvent.ACTION_ASSIGNED_DOCUMENT_REVIEW,
            "display_name": "Action: Document Review",
            "description": "Triggered when a document review action is assigned",
            "available_variables": ["first_name", "last_name", "email", "action_title", "action_description", "action_url", "deadline", "event_name"]
        }
    ]

    return {"events": events}


@router.get("/email-workflows/{workflow_id}")
async def get_workflow(
    workflow_id: int,
    current_user: User = Depends(require_permission("email.manage_workflows")),
    db: AsyncSession = Depends(get_db)
):
    """Get a single workflow by ID."""
    from app.models.email_workflow import EmailWorkflow
    from app.schemas.workflow import WorkflowResponse

    result = await db.execute(
        select(EmailWorkflow).where(EmailWorkflow.id == workflow_id)
    )
    workflow = result.scalar_one_or_none()

    if not workflow:
        raise not_found("Workflow")

    return WorkflowResponse.model_validate(workflow)


@router.post("/email-workflows")
async def create_workflow(
    workflow_data: dict,
    current_user: User = Depends(require_permission("email.manage_workflows")),
    db: AsyncSession = Depends(get_db)
):
    """Create a new email workflow."""
    from app.models.email_workflow import EmailWorkflow
    from app.schemas.workflow import WorkflowCreate, WorkflowResponse

    # Validate with schema
    workflow_create = WorkflowCreate(**workflow_data)

    # Check if name already exists
    existing = await db.execute(
        select(EmailWorkflow).where(EmailWorkflow.name == workflow_create.name)
    )
    if existing.scalar_one_or_none():
        raise bad_request(f"Workflow with name '{workflow_create.name}' already exists")

    # Create workflow
    workflow = EmailWorkflow(
        name=workflow_create.name,
        display_name=workflow_create.display_name,
        description=workflow_create.description,
        trigger_event=workflow_create.trigger_event,
        template_name=workflow_create.template_name,
        priority=workflow_create.priority,
        custom_vars=workflow_create.custom_vars or {},
        delay_minutes=workflow_create.delay_minutes,
        send_immediately=workflow_create.send_immediately,
        is_enabled=workflow_create.is_enabled,
        from_email=workflow_create.from_email,
        from_name=workflow_create.from_name,
        created_by_id=current_user.id
    )

    db.add(workflow)
    await db.commit()
    await db.refresh(workflow)

    # Audit log
    audit_service = AuditService(db)
    await audit_service.log_workflow_create(
        user_id=current_user.id,
        workflow_id=workflow.id,
        details={
            "name": workflow.name,
            "display_name": workflow.display_name,
            "trigger_event": workflow.trigger_event,
            "template_name": workflow.template_name,
            "priority": workflow.priority,
            "is_enabled": workflow.is_enabled
        }
    )

    return WorkflowResponse.model_validate(workflow)


@router.put("/email-workflows/{workflow_id}")
async def update_workflow(
    workflow_id: int,
    workflow_data: dict,
    current_user: User = Depends(require_permission("email.manage_workflows")),
    db: AsyncSession = Depends(get_db)
):
    """Update an existing workflow."""
    from app.models.email_workflow import EmailWorkflow
    from app.schemas.workflow import WorkflowUpdate, WorkflowResponse

    # Get workflow
    result = await db.execute(
        select(EmailWorkflow).where(EmailWorkflow.id == workflow_id)
    )
    workflow = result.scalar_one_or_none()

    if not workflow:
        raise not_found("Workflow")

    # Validate with schema
    workflow_update = WorkflowUpdate(**workflow_data)

    # Track changes for audit log
    changes = {}

    # Update fields
    if workflow_update.display_name is not None:
        changes["display_name"] = {"old": workflow.display_name, "new": workflow_update.display_name}
        workflow.display_name = workflow_update.display_name
    if workflow_update.description is not None:
        changes["description"] = {"old": workflow.description, "new": workflow_update.description}
        workflow.description = workflow_update.description
    if workflow_update.trigger_event is not None:
        changes["trigger_event"] = {"old": workflow.trigger_event, "new": workflow_update.trigger_event}
        workflow.trigger_event = workflow_update.trigger_event
    if workflow_update.template_name is not None:
        changes["template_name"] = {"old": workflow.template_name, "new": workflow_update.template_name}
        workflow.template_name = workflow_update.template_name
    if workflow_update.priority is not None:
        changes["priority"] = {"old": workflow.priority, "new": workflow_update.priority}
        workflow.priority = workflow_update.priority
    if workflow_update.custom_vars is not None:
        changes["custom_vars"] = {"old": workflow.custom_vars, "new": workflow_update.custom_vars}
        workflow.custom_vars = workflow_update.custom_vars
    if workflow_update.delay_minutes is not None:
        changes["delay_minutes"] = {"old": workflow.delay_minutes, "new": workflow_update.delay_minutes}
        workflow.delay_minutes = workflow_update.delay_minutes
    if workflow_update.send_immediately is not None:
        changes["send_immediately"] = {"old": workflow.send_immediately, "new": workflow_update.send_immediately}
        workflow.send_immediately = workflow_update.send_immediately
    if workflow_update.is_enabled is not None:
        changes["is_enabled"] = {"old": workflow.is_enabled, "new": workflow_update.is_enabled}
        workflow.is_enabled = workflow_update.is_enabled
    if workflow_update.from_email is not None:
        changes["from_email"] = {"old": workflow.from_email, "new": workflow_update.from_email}
        workflow.from_email = workflow_update.from_email or None  # empty string → NULL
    if workflow_update.from_name is not None:
        changes["from_name"] = {"old": workflow.from_name, "new": workflow_update.from_name}
        workflow.from_name = workflow_update.from_name or None  # empty string → NULL

    await db.commit()
    await db.refresh(workflow)

    # Audit log
    if changes:
        audit_service = AuditService(db)
        await audit_service.log_workflow_update(
            user_id=current_user.id,
            workflow_id=workflow.id,
            changes=changes
        )

    return WorkflowResponse.model_validate(workflow)


@router.delete("/email-workflows/{workflow_id}")
async def delete_workflow(
    workflow_id: int,
    current_user: User = Depends(require_permission("email.manage_workflows")),
    db: AsyncSession = Depends(get_db)
):
    """Delete a workflow (system workflows cannot be deleted)."""
    from app.models.email_workflow import EmailWorkflow

    # Get workflow
    result = await db.execute(
        select(EmailWorkflow).where(EmailWorkflow.id == workflow_id)
    )
    workflow = result.scalar_one_or_none()

    if not workflow:
        raise not_found("Workflow")

    if workflow.is_system:
        raise bad_request("Cannot delete system workflows")

    # Audit log (before deletion)
    audit_service = AuditService(db)
    await audit_service.log_workflow_delete(
        user_id=current_user.id,
        workflow_id=workflow.id,
        details={
            "name": workflow.name,
            "display_name": workflow.display_name,
            "trigger_event": workflow.trigger_event,
            "template_name": workflow.template_name
        }
    )

    await db.delete(workflow)
    await db.commit()

    return {"success": True, "message": "Workflow deleted successfully"}


# ---- Discord Invite Management ----

@router.post("/participants/{user_id}/regenerate-discord-invite")
async def regenerate_discord_invite(
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("discord.manage"))
):
    """Reset a participant's Discord invite for the current event.

    Cipherbot creates the new invite (pending-creation) and revokes the old one
    (pending-revocation), usually within a minute or two. Returns "pending".
    """
    from app.models.event import EventParticipation
    from app.services.event_service import EventService
    from app.config import get_settings
    from datetime import datetime, timezone

    settings = get_settings()
    if not settings.DISCORD_INVITE_ENABLED:
        raise bad_request("Discord invite generation is not enabled")

    # Get participant
    user_result = await db.execute(select(User).where(User.id == user_id))
    user = user_result.scalar_one_or_none()
    if not user:
        raise not_found("User")

    # Get active event
    event_service = EventService(db)
    event = await event_service.get_active_event()
    if not event:
        raise bad_request("No active event")

    if not event.discord_channel_id:
        raise bad_request("No Discord channel configured for this event")

    # Get participation
    part_result = await db.execute(
        select(EventParticipation).where(
            EventParticipation.user_id == user_id,
            EventParticipation.event_id == event.id
        ).with_for_update()
    )
    participation = part_result.scalar_one_or_none()
    if not participation:
        raise not_found("No participation found for this user and event")
    if participation.suspended_at:
        raise bad_request("This participation is suspended")

    now = datetime.now(timezone.utc)
    old_code = participation.discord_invite_code
    if old_code:
        # The bot revokes it via pending-revocation; a late report of it is refused.
        participation.discord_invite_replaced_code = old_code
        participation.discord_invite_replaced_revoked_at = None
    participation.discord_invite_code = None
    participation.discord_invite_generated_at = None
    participation.discord_invite_used_at = None
    participation.discord_verified_at = None  # Re-show "Join Discord Server" in portal
    participation.discord_invite_requested_at = now

    # Clear linked Discord identity so portal stops showing "Discord Linked"
    user.discord_username = None
    user.snowflake_id = None
    user.discord_left_at = None  # the link is gone, so is its leave record (#175)
    user.discord_left_reason = None

    await db.commit()

    return {
        "success": True,
        "pending": True,
        "message": f"Discord invite reset for {user.email}; Cipherbot will create the new invite shortly",
        "invite_link": None,
    }


# ============== Permission Overrides ==============

@router.put("/participants/{participant_id}/permission-overrides")
async def update_permission_overrides(
    participant_id: int,
    data: PermissionOverrideUpdate,
    request: Request,
    current_user: User = Depends(require_permission("admin.manage_roles")),
    service: ParticipantService = Depends(get_participant_service),
    db: AsyncSession = Depends(get_db)
):
    """
    Update a participant's permission overrides.

    Requires admin.manage_roles permission.
    """
    participant = await service.get_participant(participant_id)
    if not participant:
        raise not_found("Participant")

    old_overrides = participant.permission_overrides or {}
    new_overrides = {}
    if data.add:
        new_overrides["add"] = data.add
    if data.remove:
        new_overrides["remove"] = data.remove

    participant.permission_overrides = new_overrides
    await db.commit()
    await db.refresh(participant)

    # Audit log
    ip_address, user_agent = extract_client_metadata(request)
    audit_service = AuditService(db)
    await audit_service.log_user_update(
        user_id=current_user.id,
        updated_user_id=participant_id,
        changes={
            "permission_overrides": {
                "old": old_overrides,
                "new": new_overrides,
            }
        },
        ip_address=ip_address,
        user_agent=user_agent,
    )

    return await build_participant_response(participant, db)


# ============== Role Assignment by ID ==============

@router.put("/participants/{participant_id}/assign-role")
async def assign_participant_role(
    participant_id: int,
    data: RoleAssignRequest,
    request: Request,
    current_user: User = Depends(require_permission("admin.manage_roles")),
    db: AsyncSession = Depends(get_db)
):
    """
    Assign a role to a participant by role_id.

    Sets user.role_id and syncs user.role to the role's base_type.
    Clears any permission overrides.
    """
    # Look up the target role
    role_result = await db.execute(select(Role).where(Role.id == data.role_id))
    role = role_result.scalar_one_or_none()
    if not role:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Role not found",
        )

    # Query on the route's `db` session so the mutation+commit happen on the same session.
    # See: get_db duplication issue (services use a different session via app.database.get_db).
    part_result = await db.execute(
        select(User)
        .options(selectinload(User.sponsor), selectinload(User.event_participations))
        .where(User.id == participant_id)
    )
    participant = part_result.scalar_one_or_none()
    if not participant:
        raise not_found("Participant")

    # Block elevation to admin if user has event participation history
    if role.base_type == UserRole.ADMIN.value and participant.role != UserRole.ADMIN.value:
        from app.models.event import EventParticipation
        ep_count_result = await db.execute(
            select(func.count(EventParticipation.id))
            .where(EventParticipation.user_id == participant_id)
        )
        ep_count = ep_count_result.scalar() or 0
        if ep_count > 0:
            raise bad_request(
                f"Cannot elevate {participant.email} to admin — they have participation "
                f"history ({ep_count} event(s)). Create a separate admin account instead."
            )

    old_role = participant.role

    # Update role fields
    participant.role_id = role.id
    participant.role = role.base_type  # Keep legacy column in sync
    participant.is_admin = role.base_type == "admin"
    participant.permission_overrides = {}  # Reset overrides on role change

    await db.commit()

    # Audit log
    ip_address, user_agent = extract_client_metadata(request)
    audit_service = AuditService(db)
    await audit_service.log_role_change(
        user_id=current_user.id,
        target_user_id=participant_id,
        old_role=old_role,
        new_role=f"{role.name} ({role.base_type})",
        ip_address=ip_address,
        user_agent=user_agent,
    )

    # Re-fetch participant with relationships loaded on the same `db` session
    refreshed_result = await db.execute(
        select(User)
        .options(selectinload(User.sponsor), selectinload(User.event_participations))
        .where(User.id == participant_id)
    )
    refreshed = refreshed_result.scalar_one_or_none()
    return await build_participant_response(refreshed, db)
