"""Sponsor-specific routes for managing invitees."""
import logging
from typing import Optional
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update

from app.api.exceptions import not_found, forbidden, bad_request, conflict, server_error
from app.dependencies import get_db, require_permission, PermissionChecker
from app.api.utils.request import extract_client_metadata
from app.api.utils.pagination import calculate_pagination
from app.api.utils.dependencies import get_participant_service
from app.models.user import User
from app.models.role import Role
from app.services.participant_service import ParticipantService
from app.schemas.participant import (
    ParticipantResponse,
    SponsorInviteeListResponse,
    SponsorInviteeStats,
    InviteeCreateRequest,
    InviteeUpdateRequest
)
from app.api.utils.response_builders import build_participant_response


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/sponsors", tags=["sponsors"])


@router.get("/my-invitees", response_model=SponsorInviteeListResponse)
async def list_my_invitees(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: Optional[str] = None,
    confirmed: Optional[str] = None,
    has_vpn: Optional[bool] = None,
    is_active: Optional[bool] = None,
    role_id: Optional[int] = None,
    sort_by: str = Query("created_at"),
    sort_order: str = Query("desc"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("participants.view")),
    service: ParticipantService = Depends(get_participant_service)
):
    """
    List all invitees sponsored by the current user.

    Supports pagination, search, filtering, and sorting.
    """
    logger.info(f"Sponsor {current_user.id} listing invitees (page={page}, search={search})")

    # Auto-filter by sponsor_id - sponsors can only see their own invitees
    participants, total = await service.list_participants(
        sponsor_id=current_user.id,  # Critical: enforce data isolation
        page=page,
        page_size=page_size,
        search=search,
        confirmed=confirmed,
        has_vpn=has_vpn,
        is_active=is_active,
        role_id=role_id,
        sort_by=sort_by,
        sort_order=sort_order
    )

    # Build responses
    items = [await build_participant_response(p, db) for p in participants]

    _, total_pages = calculate_pagination(total, page, page_size)

    return SponsorInviteeListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages
    )


@router.get("/my-invitees/stats", response_model=SponsorInviteeStats)
async def get_my_invitees_stats(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("participants.view")),
    service: ParticipantService = Depends(get_participant_service)
):
    """
    Get statistics for the current sponsor's invitees.
    """
    logger.info(f"Sponsor {current_user.id} fetching invitee statistics")

    # Get stats filtered by sponsor_id
    stats = await service.get_statistics(sponsor_id=current_user.id)

    return SponsorInviteeStats(
        total_invitees=stats.get("total_invitees", 0),
        confirmed_count=stats.get("confirmed_count", 0),
        unconfirmed_count=stats.get("unconfirmed_count", 0),
        with_vpn_count=stats.get("with_vpn_count", 0),
        without_vpn_count=stats.get("without_vpn_count", 0),
        active_count=stats.get("active_count", 0),
        inactive_count=stats.get("inactive_count", 0)
    )


@router.get("/my-invitees/{invitee_id}", response_model=ParticipantResponse)
async def get_my_invitee(
    invitee_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("participants.view")),
    service: ParticipantService = Depends(get_participant_service)
):
    """
    Get details for a specific invitee.

    Only returns the invitee if sponsored by the current user.
    """
    logger.info(f"Sponsor {current_user.id} fetching invitee {invitee_id}")
    invitee = await service.get_participant(invitee_id)

    # Verify ownership - critical security check
    if not invitee or invitee.sponsor_id != current_user.id:
        logger.warning(
            f"Sponsor {current_user.id} attempted to access invitee {invitee_id} "
            f"(not their invitee)"
        )
        raise not_found("Invitee not found")

    return await build_participant_response(invitee, db)


@router.post("/my-invitees", response_model=ParticipantResponse)
async def create_my_invitee(
    request: Request,
    data: InviteeCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("participants.view")),
    service: ParticipantService = Depends(get_participant_service)
):
    """
    Create a new invitee with the current user as sponsor.

    The sponsor_id is automatically set to the current user.
    """
    logger.info(
        f"Sponsor {current_user.id} creating invitee: {data.first_name} {data.last_name} "
        f"({data.email})"
    )

    # Do-not-invite list first, so nothing else about the person is revealed
    from app.services.invite_suppression_service import (
        InviteSuppressionService, SUPPRESSED_MESSAGE,
    )
    if await InviteSuppressionService(db).is_suppressed(data.email):
        raise conflict(SUPPRESSED_MESSAGE)

    # Check if user already exists
    from app.api.utils.validation import normalize_email
    normalized_email = normalize_email(data.email)

    result = await db.execute(
        select(User).where(User.email_normalized == normalized_email)
    )
    existing_user = result.scalar_one_or_none()

    if existing_user:
        # User already exists - provide helpful error message
        sponsor_info = "no sponsor"
        if existing_user.sponsor_id:
            sponsor_result = await db.execute(
                select(User).where(User.id == existing_user.sponsor_id)
            )
            sponsor = sponsor_result.scalar_one_or_none()
            if sponsor:
                sponsor_info = f"{sponsor.first_name} {sponsor.last_name} ({sponsor.email})"
            else:
                sponsor_info = f"sponsor ID {existing_user.sponsor_id}"

        error_msg = (
            f"User with email '{data.email}' already exists. "
            f"Name: {existing_user.first_name} {existing_user.last_name}, "
            f"Role: {existing_user.role}, "
            f"Sponsor: {sponsor_info}"
        )

        logger.warning(
            f"Sponsor {current_user.id} attempted to create duplicate invitee: {data.email}. "
            f"Existing user ID: {existing_user.id}, sponsored by: {sponsor_info}"
        )

        raise conflict(error_msg)

    # Resolve target role (default to system invitee role if not specified)
    target_role = None
    if data.role_id:
        role_result = await db.execute(select(Role).where(Role.id == data.role_id))
        target_role = role_result.scalar_one_or_none()
        if not target_role:
            raise bad_request(f"Role with ID {data.role_id} not found")
        if target_role.base_type != "invitee":
            raise forbidden("Sponsors can only create invitee-type participants")
        # Enforce allowed_role_ids restriction
        if current_user.role_obj and current_user.role_obj.allowed_role_ids:
            if target_role.id not in current_user.role_obj.allowed_role_ids:
                raise forbidden(f"You are not allowed to create participants with the '{target_role.name}' role")
    else:
        # Default to system invitee role
        role_result = await db.execute(
            select(Role).where(Role.slug == "invitee", Role.is_system == True)
        )
        target_role = role_result.scalar_one_or_none()

    # Set role_id at creation time (avoids detached instance issues from post-commit updates)
    target_role_id = target_role.id if target_role else None
    invitee = await service.create_participant(
        email=data.email,
        first_name=data.first_name,
        last_name=data.last_name,
        country=data.country,
        role="invitee",  # Always create as invitee base type
        role_id=target_role_id,
        sponsor_id=current_user.id,  # Auto-assign current sponsor
        confirmed=data.confirmed,
        discord_username=data.discord_username
    )

    if data.referrer_is_guardian:
        # Write the link through `db`, the session committed below, rather than
        # setting it on the service-loaded `invitee` (see #31).
        from app.models.guardian_consent import GuardianLinkStatus
        await db.execute(
            update(User).where(User.id == invitee.id).values(
                guardian_user_id=current_user.id,
                guardian_link_status=GuardianLinkStatus.PENDING.value,
            )
        )
        await db.commit()

    # Reload with relationships
    invitee = await service.get_participant(invitee.id)
    logger.info(f"Created invitee {invitee.id} with role_id={invitee.role_id}")

    # Audit log
    ip_address, user_agent = extract_client_metadata(request)
    from app.services.audit_service import AuditService
    audit_service = AuditService(db)
    await audit_service.log(
        user_id=current_user.id,
        action="CREATE_INVITEE",
        resource_type="USER",
        resource_id=invitee.id,
        details={
            "invitee_email": data.email,
            "invitee_name": f"{data.first_name} {data.last_name}",
            "sponsor_id": current_user.id
        },
        ip_address=ip_address,
        user_agent=user_agent
    )

    logger.info(f"Sponsor {current_user.id} created invitee {invitee.id}")

    # Check if there's an active event and queue invitation email
    from app.services.event_service import EventService
    event_service = EventService(db)
    active_event = await event_service.get_active_event()

    if active_event:
        # Check EventParticipation status for current event
        from app.models.event import ParticipationStatus
        participation = await invitee.get_current_event_participation(db)

        # Send only if not yet confirmed/declined (invited, no_response, or no record yet)
        if not participation or participation.status in [
            ParticipationStatus.INVITED.value,
            ParticipationStatus.NO_RESPONSE.value
        ]:
            # Queue invitation email using helper function
            from app.services.email_service import queue_invitation_email_for_user

            await queue_invitation_email_for_user(
                user=invitee,
                event=active_event,
                session=db,
                force=False
            )
            await db.commit()

            logger.info(f"Queued invitation email for new invitee {invitee.id}")

    return await build_participant_response(invitee, db)


@router.put("/my-invitees/{invitee_id}", response_model=ParticipantResponse)
async def update_my_invitee(
    invitee_id: int,
    request: Request,
    data: InviteeUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("participants.view")),
    service: ParticipantService = Depends(get_participant_service)
):
    """
    Update an invitee's information.

    Sponsors can only update limited fields:
    - email, first_name, last_name, country, role_id, discord_username

    Cannot update: role, sponsor_id, pandas_username, is_admin, is_active,
    email_status, pandas_password, confirmed. role_id is restricted to
    invitee-type roles the sponsor is allowed to assign.
    """
    logger.info(f"Sponsor {current_user.id} updating invitee {invitee_id}")

    permissions = PermissionChecker()

    # Get and verify ownership
    invitee = await service.get_participant(invitee_id)
    if not invitee or invitee.sponsor_id != current_user.id:
        logger.warning(
            f"Sponsor {current_user.id} attempted to update invitee {invitee_id} "
            f"(not their invitee)"
        )
        raise not_found("Invitee not found")

    # Permission check
    permissions.can_edit_participant(current_user, invitee)

    # Validate role_id if provided
    update_data = data.model_dump(exclude_unset=True)
    if 'role_id' in update_data and update_data['role_id'] is not None:
        role_result = await db.execute(
            select(Role).where(Role.id == update_data['role_id'])
        )
        target_role = role_result.scalar_one_or_none()
        if not target_role:
            raise bad_request(f"Role with ID {update_data['role_id']} not found")
        if target_role.base_type != "invitee":
            raise forbidden("Sponsors can only assign invitee-type roles")
        # Enforce allowed_role_ids restriction
        if current_user.role_obj and current_user.role_obj.allowed_role_ids:
            if target_role.id not in current_user.role_obj.allowed_role_ids:
                raise forbidden(f"You are not allowed to assign the '{target_role.name}' role")
        # Sync legacy role field
        update_data['role'] = target_role.base_type

    updated = await service.update_participant(invitee_id, **update_data)

    # Audit log
    ip_address, user_agent = extract_client_metadata(request)
    from app.services.audit_service import AuditService
    audit_service = AuditService(db)
    await audit_service.log(
        user_id=current_user.id,
        action="UPDATE_INVITEE",
        resource_type="USER",
        resource_id=invitee_id,
        details={
            "changes": update_data,
            "invitee_email": updated.email,
            "sponsor_id": current_user.id
        },
        ip_address=ip_address,
        user_agent=user_agent
    )

    logger.info(f"Sponsor {current_user.id} updated invitee {invitee_id}")

    return await build_participant_response(updated, db)


@router.delete("/my-invitees/{invitee_id}")
async def delete_my_invitee(
    invitee_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("participants.remove")),
    service: ParticipantService = Depends(get_participant_service)
):
    """
    Delete an invitee.

    Sponsors can only delete their own invitees.
    """
    logger.info(f"Sponsor {current_user.id} deleting invitee {invitee_id}")

    permissions = PermissionChecker()

    # Get and verify ownership
    invitee = await service.get_participant(invitee_id)
    if not invitee or invitee.sponsor_id != current_user.id:
        logger.warning(
            f"Sponsor {current_user.id} attempted to delete invitee {invitee_id} "
            f"(not their invitee)"
        )
        raise not_found("Invitee not found")

    # Permission check (includes self-delete guard and ownership check)
    permissions.can_delete_participant(current_user, invitee)

    # Sponsors cannot delete invitees who have confirmed for the current event
    participation = await invitee.get_current_event_participation(db)
    if participation and participation.status in ("confirmed", "YES"):
        raise forbidden(
            "Cannot delete an invitee who has confirmed for the current event. "
            "Please contact an administrator."
        )

    success = await service.delete_participant(invitee_id)
    if not success:
        raise not_found("Invitee not found")

    # Audit log
    ip_address, user_agent = extract_client_metadata(request)
    from app.services.audit_service import AuditService
    audit_service = AuditService(db)
    await audit_service.log_user_delete(
        user_id=current_user.id,
        deleted_user_id=invitee_id,
        # IDs only, so the entry doesn't re-store the deleted person's identity
        details={"sponsor_id": current_user.id},
        ip_address=ip_address,
        user_agent=user_agent
    )

    logger.info(f"Sponsor {current_user.id} deleted invitee {invitee_id}")

    return {"message": "Invitee deleted successfully"}


@router.post("/my-invitees/{invitee_id}/reset-password")
async def reset_invitee_password(
    invitee_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("participants.view")),
    service: ParticipantService = Depends(get_participant_service)
):
    """
    Send a password reset link to an invitee.

    Generates a reset token and triggers the PASSWORD_RESET workflow,
    which emails the invitee a secure link to choose their own password.
    """
    import secrets
    from datetime import timedelta
    from app.services.workflow_service import WorkflowService
    from app.models.email_workflow import WorkflowTriggerEvent
    from app.config import get_settings

    logger.info(f"Sponsor {current_user.id} sending reset link for invitee {invitee_id}")

    permissions = PermissionChecker()

    # Get and verify ownership
    invitee = await service.get_participant(invitee_id)
    if not invitee or invitee.sponsor_id != current_user.id:
        logger.warning(
            f"Sponsor {current_user.id} attempted to reset password for invitee {invitee_id} "
            f"(not their invitee)"
        )
        raise not_found("Invitee not found")

    # Permission check
    permissions.can_edit_participant(current_user, invitee)

    # Generate reset token (same flow as self-service)
    reset_token = secrets.token_urlsafe(32)
    reset_expires = datetime.now(timezone.utc) + timedelta(minutes=15)

    # Write through the session we commit: invitee was loaded by the service, and
    # setting attributes on it doesn't reach `db` if the two ever differ (#31).
    await db.execute(
        update(User)
        .where(User.id == invitee.id)
        .values(password_reset_token=reset_token, password_reset_expires=reset_expires)
    )
    await db.commit()

    # Trigger PASSWORD_RESET workflow (sends reset link email)
    settings = get_settings()
    reset_url = f"{settings.FRONTEND_URL}/reset-password?token={reset_token}"

    workflow_service = WorkflowService(db)
    await workflow_service.trigger_workflow(
        trigger_event=WorkflowTriggerEvent.PASSWORD_RESET,
        user_id=invitee.id,
        custom_vars={
            "reset_url": reset_url,
            "reset_token": reset_token,
            "first_name": invitee.first_name,
            "last_name": invitee.last_name,
            "email": invitee.email,
            "expiry_time": "15 minutes",
        }
    )

    # Audit log
    ip_address, user_agent = extract_client_metadata(request)
    from app.services.audit_service import AuditService
    audit_service = AuditService(db)
    await audit_service.log(
        user_id=current_user.id,
        action="SEND_RESET_LINK_INVITEE",
        resource_type="USER",
        resource_id=invitee_id,
        details={
            "invitee_email": invitee.email,
            "sponsor_id": current_user.id
        },
        ip_address=ip_address,
        user_agent=user_agent
    )

    logger.info(f"Sponsor {current_user.id} sent reset link for invitee {invitee_id}")

    return {
        "success": True,
        "message": f"Password reset link sent to {invitee.email}"
    }


@router.post("/my-invitees/{invitee_id}/resend-invite")
async def resend_invitee_invitation(
    invitee_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("participants.view")),
    service: ParticipantService = Depends(get_participant_service)
):
    """
    Resend invitation email to an invitee.

    Generates a new confirmation code and bypasses 24-hour duplicate protection.
    """
    logger.info(f"Sponsor {current_user.id} resending invitation for invitee {invitee_id}")

    permissions = PermissionChecker()

    # Get and verify ownership
    invitee = await service.get_participant(invitee_id)
    if not invitee or invitee.sponsor_id != current_user.id:
        logger.warning(
            f"Sponsor {current_user.id} attempted to resend invitation for invitee {invitee_id} "
            f"(not their invitee)"
        )
        raise not_found("Invitee not found")

    # Permission check
    permissions.can_edit_participant(current_user, invitee)

    # Validate participant is eligible for invitation resend
    if invitee.role not in ['invitee', 'sponsor']:
        raise bad_request(f"Cannot resend invitation to {invitee.role} role. Only invitees and sponsors can receive invitations.")

    # Check EventParticipation status for current event
    from app.models.event import ParticipationStatus
    participation = await invitee.get_current_event_participation(db)
    if participation and participation.status == ParticipationStatus.CONFIRMED.value:
        raise bad_request("Participant has already confirmed for current event. Cannot resend invitation to confirmed users.")

    if not invitee.is_active:
        raise bad_request("Cannot resend invitation to inactive participant.")

    # Check email status
    if invitee.email_status in ['BOUNCED', 'SPAM_REPORTED', 'UNSUBSCRIBED']:
        raise bad_request(f"Cannot send email: email status is {invitee.email_status}")

    # Get active event for email context
    from app.models.event import Event
    from sqlalchemy import select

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
            user=invitee,
            event=event,
            session=db,
            force=True  # Bypass 24-hour duplicate check for resends
        )
        await db.commit()

        logger.info(
            f"Sponsor {current_user.id} queued resend invitation for invitee {invitee_id} "
            f"({invitee.email}) [queue_id: {queue_entry.id}]"
        )
    except InvitationSuppressed:
        raise conflict(SUPPRESSED_MESSAGE)
    except Exception as e:
        logger.error(f"Failed to queue resend invitation for invitee {invitee_id}: {str(e)}")
        raise server_error(f"Failed to queue invitation email: {str(e)}")

    # Audit log
    ip_address, user_agent = extract_client_metadata(request)
    from app.services.audit_service import AuditService
    audit_service = AuditService(db)
    await audit_service.log(
        user_id=current_user.id,
        action="RESEND_INVITATION",
        resource_type="USER",
        resource_id=invitee_id,
        details={
            "invitee_email": invitee.email,
            "sponsor_id": current_user.id,
            "event_id": event.id,
            "event_name": event.name
        },
        ip_address=ip_address,
        user_agent=user_agent
    )

    return {
        "success": True,
        "message": f"Invitation email queued for {invitee.email}",
        "queue_id": queue_entry.id,
        "confirmation_code_updated": True
    }
