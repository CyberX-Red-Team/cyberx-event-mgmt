"""Event API routes for event and participation management."""
import logging
from typing import Optional
from fastapi import APIRouter, Depends, status, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import (
    get_db,
    get_current_active_user,
    require_permission,
)
from app.api.exceptions import not_found, forbidden, bad_request, conflict, server_error
from app.utils.encryption import EncryptionError
from app.api.utils.pagination import calculate_pagination
from app.api.utils.dependencies import get_event_service
from app.models.user import User, participation_summary
from app.models.event import generate_slug
from app.services.event_service import EventHasVPNCredentials, EventService
from app.schemas.event import (
    EventCreate,
    EventUpdate,
    EventResponse,
    EventListResponse,
    EventParticipationResponse,
    EventParticipationListResponse,
    ParticipationHistoryResponse,
    SSHKeyPairResponse,
    EventSSHPrivateKeyResponse,
)
from app.utils.ssh_keys import generate_ssh_keypair

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/events", tags=["Events"])


# ============== Event Management (Admin Only) ==============

@router.get("", response_model=EventListResponse)
async def list_events(
    current_user: User = Depends(require_permission("events.view")),
    service: EventService = Depends(get_event_service)
):
    """List all events."""
    events = await service.list_events()

    items = []
    for event in events:
        stats = await service.get_event_statistics(event.id)
        items.append(EventResponse(
            id=event.id,
            year=event.year,
            name=event.name,
            slug=event.slug,
            start_date=event.start_date,
            end_date=event.end_date,
            event_time=event.event_time,
            event_location=event.event_location,
            terms_version=event.terms_version,
            is_active=event.is_active,
            created_at=event.created_at,
            updated_at=event.updated_at,
            total_invited=stats["total_invited"],
            total_confirmed=stats["total_confirmed"],
            total_declined=stats["total_declined"],
            total_no_response=stats["total_no_response"]
        ))

    return EventListResponse(items=items, total=len(items))


@router.get("/active")
async def get_active_event(
    current_user: User = Depends(get_current_active_user),
    service: EventService = Depends(get_event_service),
    db: AsyncSession = Depends(get_db)
):
    """Get the currently active event with user's participation data."""
    event = await service.get_active_event()
    if not event:
        return {"active": False, "event": None, "participation": None}

    event_response = EventResponse(
        id=event.id,
        year=event.year,
        name=event.name,
        slug=event.slug,
        start_date=event.start_date,
        end_date=event.end_date,
        event_time=event.event_time,
        event_location=event.event_location,
        terms_version=event.terms_version,
        is_active=event.is_active,
        vpn_available=getattr(event, 'vpn_available', False),
        test_mode=getattr(event, 'test_mode', False),
        ssh_public_key="available" if event.ssh_private_key else None,
        created_at=event.created_at,
        updated_at=event.updated_at
    )

    # Get user's participation for this event (includes Discord invite)
    from sqlalchemy import select
    from app.models.event import EventParticipation
    part_result = await db.execute(
        select(EventParticipation).where(
            EventParticipation.user_id == current_user.id,
            EventParticipation.event_id == event.id
        )
    )
    part = part_result.scalar_one_or_none()

    participation_data = None
    user_perms = current_user.get_effective_permissions()
    if part and "discord.view" in user_perms and (part.discord_invite_code or part.discord_invite_requested_at):
        from app.config import get_settings
        discord_verified = bool(part.discord_verified_at)
        # discord_invite_used_at is set by the bot's /verify.
        discord_joined = bool(part.discord_invite_used_at)
        discord_invite_link = None
        if part.discord_invite_code and not discord_joined and get_settings().DISCORD_INVITE_ENABLED:
            discord_invite_link = f"https://discord.gg/{part.discord_invite_code}"

        participation_data = {
            "discord_invite_link": discord_invite_link,
            "discord_invite_code": part.discord_invite_code if not discord_verified else None,
            "discord_joined": discord_joined,
            "discord_verified": discord_verified,
            # Requested; Cipherbot hasn't created it yet.
            "discord_invite_pending": bool(not part.discord_invite_code and part.discord_invite_requested_at
                                           and not discord_verified),
            # Linked, but the bot reported they left the server (#175).
            "discord_left": bool(current_user.snowflake_id and current_user.discord_left_at),
            "discord_left_reason": current_user.discord_left_reason if current_user.discord_left_at else None,
            "discord_can_rejoin": _can_rejoin(current_user, event, part),
        }
        if participation_data["discord_left"] and part.discord_invite_requested_at and not part.discord_invite_code:
            participation_data["discord_invite_pending"] = True

    return {
        "active": True,
        "event": event_response,
        "participation": participation_data
    }


def _can_rejoin(user: User, event, part) -> bool:
    """A linked user who left (not banned) may ask for a new invite (#175)."""
    from app.config import get_settings
    return bool(
        user.snowflake_id and user.discord_left_at
        and user.discord_left_reason != "banned"
        and part is not None and part.suspended_at is None
        and event.discord_channel_id and not event.is_archived
        and get_settings().DISCORD_INVITE_ENABLED
        and not part.discord_invite_requested_at          # already asked
        and not (part.discord_invite_code and not part.discord_invite_used_at)  # unused invite ready
    )


@router.post("/active/discord-rejoin")
async def request_discord_rejoin(
    current_user: User = Depends(get_current_active_user),
    service: EventService = Depends(get_event_service),
    db: AsyncSession = Depends(get_db),
):
    """Ask for a new single-use Discord invite after leaving the server (#175).

    The user stays linked, so on rejoining the bot restores their roles
    without another /verify. Cipherbot creates the invite through the usual
    pending-creation flow; the used one is queued for revocation like an
    admin reset does.
    """
    from datetime import datetime, timezone
    from sqlalchemy import select
    from app.models.audit_log import AuditLog
    from app.models.event import EventParticipation

    if "discord.view" not in current_user.get_effective_permissions():
        raise forbidden("Discord isn't available for your account")
    event = await service.get_active_event()
    if not event:
        raise bad_request("There's no active event")
    part = (await db.execute(
        select(EventParticipation).where(
            EventParticipation.user_id == current_user.id,
            EventParticipation.event_id == event.id,
        ).with_for_update()
    )).scalar_one_or_none()
    if not _can_rejoin(current_user, event, part):
        raise conflict("A new Discord invite isn't available right now")

    now = datetime.now(timezone.utc)
    if part.discord_invite_code:
        # Single-use and already used; the bot deletes it via pending-revocation.
        part.discord_invite_replaced_code = part.discord_invite_code
        part.discord_invite_replaced_revoked_at = None
    part.discord_invite_code = None
    part.discord_invite_generated_at = None
    part.discord_invite_used_at = None
    part.discord_invite_requested_at = now
    db.add(AuditLog(
        action="DISCORD_REJOIN_REQUESTED", user_id=current_user.id, resource_type="USER",
        resource_id=current_user.id, details={"event_id": event.id, "participation_id": part.id},
    ))
    await db.commit()
    return {"success": True, "pending": True,
            "message": "A new Discord invite is being prepared. It usually takes a few minutes."}


@router.get("/{event_id}", response_model=EventResponse)
async def get_event(
    event_id: int,
    current_user: User = Depends(require_permission("events.view")),
    service: EventService = Depends(get_event_service)
):
    """Get a specific event by ID."""
    event = await service.get_event(event_id)
    if not event:
        raise not_found("Event not found")

    return EventResponse(
        id=event.id,
        year=event.year,
        name=event.name,
        slug=event.slug,
        start_date=event.start_date,
        end_date=event.end_date,
        event_time=event.event_time,
        event_location=event.event_location,
        terms_version=event.terms_version,
        is_active=event.is_active,
        vpn_available=getattr(event, 'vpn_available', False),
        test_mode=getattr(event, 'test_mode', False),
        created_at=event.created_at,
        updated_at=event.updated_at
    )


@router.post("", response_model=EventResponse, status_code=status.HTTP_201_CREATED)
async def create_event(
    data: EventCreate,
    current_user: User = Depends(require_permission("events.create")),
    service: EventService = Depends(get_event_service)
):
    """Create a new event. Admin only."""
    # Auto-generate slug from name if not provided
    slug = data.slug if data.slug else generate_slug(data.name)

    # Check if slug already exists
    existing = await service.get_event_by_slug(slug)
    if existing:
        raise bad_request(f"An event with slug '{slug}' already exists. Please choose a different name or provide a custom slug.")

    event = await service.create_event(
        year=data.year,
        name=data.name,
        slug=slug,
        start_date=data.start_date,
        end_date=data.end_date,
        event_time=data.event_time,
        event_location=data.event_location,
        terms_version=data.terms_version,
        terms_content=data.terms_content,
        is_active=data.is_active
    )

    return EventResponse(
        id=event.id,
        year=event.year,
        name=event.name,
        slug=event.slug,
        start_date=event.start_date,
        end_date=event.end_date,
        event_time=event.event_time,
        event_location=event.event_location,
        terms_version=event.terms_version,
        is_active=event.is_active,
        vpn_available=getattr(event, 'vpn_available', False),
        test_mode=getattr(event, 'test_mode', False),
        created_at=event.created_at,
        updated_at=event.updated_at
    )


@router.put("/{event_id}", response_model=EventResponse)
async def update_event(
    event_id: int,
    data: EventUpdate,
    current_user: User = Depends(require_permission("events.edit")),
    service: EventService = Depends(get_event_service)
):
    """Update an event. Admin only."""
    # Get event before update to check old values
    old_event = await service.get_event(event_id)
    if not old_event:
        raise not_found("Event not found")

    old_is_active = old_event.is_active
    old_test_mode = getattr(old_event, 'test_mode', False)
    old_registration_open = getattr(old_event, 'registration_open', False)

    # Update the event
    event = await service.update_event(event_id, **data.model_dump(exclude_unset=True))
    if not event:
        raise not_found("Event not found")

    # Check what changed
    new_is_active = event.is_active
    new_test_mode = getattr(event, 'test_mode', False)
    new_registration_open = getattr(event, 'registration_open', False)

    became_active = not old_is_active and new_is_active
    entered_test_mode = not old_test_mode and new_test_mode
    exited_test_mode = old_test_mode and not new_test_mode
    registration_opened = not old_registration_open and new_registration_open

    logger.info(
        f"Event {event_id} update check: "
        f"became_active={became_active}, entered_test_mode={entered_test_mode}, "
        f"exited_test_mode={exited_test_mode}, registration_opened={registration_opened}, "
        f"is_active={new_is_active}"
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
        (exited_test_mode and event.is_active and new_registration_open)
    )

    if should_trigger:
        logger.info(
            f"Triggering invitation email workflow for event {event.name} (ID: {event.id}) "
            f"[became_active={became_active}, entered_test_mode={entered_test_mode}, "
            f"exited_test_mode={exited_test_mode}, registration_opened={registration_opened}, "
            f"test_mode={new_test_mode}]"
        )
        from app.tasks.invitation_emails import schedule_invitation_emails
        schedule_invitation_emails(event.id, event.name, test_mode=new_test_mode)
        logger.info(
            f"Invitation email workflow scheduled for event {event.name} "
            f"[test_mode={new_test_mode}]"
        )

    return EventResponse(
        id=event.id,
        year=event.year,
        name=event.name,
        slug=event.slug,
        start_date=event.start_date,
        end_date=event.end_date,
        event_time=event.event_time,
        event_location=event.event_location,
        terms_version=event.terms_version,
        is_active=event.is_active,
        vpn_available=getattr(event, 'vpn_available', False),
        test_mode=getattr(event, 'test_mode', False),
        created_at=event.created_at,
        updated_at=event.updated_at
    )


@router.delete("/{event_id}")
async def delete_event(
    event_id: int,
    current_user: User = Depends(require_permission("events.delete")),
    service: EventService = Depends(get_event_service)
):
    """Delete an event. Admin only.

    Refused (409) while the event still has VPN credentials (#46): archive it
    or delete its VPN pool first.
    """
    try:
        success = await service.delete_event(event_id)
    except EventHasVPNCredentials as e:
        raise conflict(str(e))
    if not success:
        raise not_found("Event not found")

    return {"message": "Event deleted successfully"}


# ============== Participation Management ==============

@router.get("/{event_id}/participants", response_model=EventParticipationListResponse)
async def list_event_participants(
    event_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    status: Optional[str] = Query(None, description="Filter by status: invited, confirmed, declined, no_response"),
    current_user: User = Depends(require_permission("events.view")),
    service: EventService = Depends(get_event_service)
):
    """List participants for an event."""
    event = await service.get_event(event_id)
    if not event:
        raise not_found("Event not found")

    participations, total = await service.get_event_participants(
        event_id=event_id,
        status=status,
        page=page,
        page_size=page_size
    )

    items = []
    for p in participations:
        items.append(EventParticipationResponse(
            id=p.id,
            user_id=p.user_id,
            event_id=p.event_id,
            status=p.status,
            invited_at=p.invited_at,
            terms_accepted_at=p.terms_accepted_at,
            confirmed_at=p.confirmed_at,
            declined_at=p.declined_at,
            declined_reason=p.declined_reason,
            created_at=p.created_at,
            updated_at=p.updated_at,
            event_year=event.year,
            event_name=event.name
        ))

    _, total_pages = calculate_pagination(total, page, page_size)

    return EventParticipationListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages
    )



@router.get("/my/history", response_model=ParticipationHistoryResponse)
async def get_my_participation_history(
    current_user: User = Depends(get_current_active_user),
    service: EventService = Depends(get_event_service)
):
    """Get current user's participation history."""
    history = await service.get_user_participation_history(current_user.id)

    items = []
    for p in history:
        items.append(EventParticipationResponse(
            id=p.id,
            user_id=p.user_id,
            event_id=p.event_id,
            status=p.status,
            invited_at=p.invited_at,
            terms_accepted_at=p.terms_accepted_at,
            confirmed_at=p.confirmed_at,
            declined_at=p.declined_at,
            declined_reason=p.declined_reason,
            created_at=p.created_at,
            updated_at=p.updated_at,
            event_year=p.event.year if p.event else None,
            event_name=p.event.name if p.event else None
        ))

    # Summarise from the rows already loaded above. current_user comes from the
    # session loader without event_participations, so its participation
    # properties would lazy-load and raise MissingGreenlet.
    summary = participation_summary(history)

    return ParticipationHistoryResponse(
        user_id=current_user.id,
        total_years_invited=summary["years_invited"],
        total_years_participated=summary["years_participated"],
        participation_rate=summary["participation_rate"],
        is_chronic_non_participant=summary["is_chronic_non_participant"],
        should_recommend_removal=summary["should_recommend_removal"],
        history=items
    )


# Participation is confirmed or declined only through the invitation link
# (/api/public/confirm/accept and /decline), which applies the age, consent and
# guardian rules. Earlier API-only confirm/decline/bulk-invite routes here called
# service methods that never existed and were removed.


# ============== Admin Reports ==============

@router.get("/reports/chronic-non-participants")
async def get_chronic_non_participants(
    current_user: User = Depends(require_permission("events.view")),
    service: EventService = Depends(get_event_service)
):
    """Get list of chronic non-participants (invited 3+ years, never participated)."""
    users = await service.get_chronic_non_participants()

    return {
        "total": len(users),
        "users": [
            {
                "id": u.id,
                "email": u.email,
                "first_name": u.first_name,
                "last_name": u.last_name,
                "years_invited": u.years_invited,
                "years_participated": u.years_participated
            }
            for u in users
        ]
    }


@router.get("/reports/recommended-removals")
async def get_recommended_removals(
    current_user: User = Depends(require_permission("events.view")),
    service: EventService = Depends(get_event_service)
):
    """Get list of invitees recommended for removal based on participation history."""
    users = await service.get_recommended_removals()

    return {
        "total": len(users),
        "users": [
            {
                "id": u.id,
                "email": u.email,
                "first_name": u.first_name,
                "last_name": u.last_name,
                "years_invited": u.years_invited,
                "years_participated": u.years_participated,
                "participation_rate": u.participation_rate,
                "is_chronic_non_participant": u.is_chronic_non_participant
            }
            for u in users
        ]
    }


# ============== SSH Key Management ==============

@router.post("/generate-ssh-keys", response_model=SSHKeyPairResponse)
async def generate_event_ssh_keys(
    current_user: User = Depends(require_permission("events.edit"))
):
    """
    Generate a new SSH key pair for event instances (admin only).

    Returns the generated public and private keys that can be saved to an event.
    """
    public_key, private_key = generate_ssh_keypair()

    return SSHKeyPairResponse(
        public_key=public_key,
        private_key=private_key
    )


@router.get("/{event_id}/ssh-private-key", response_model=EventSSHPrivateKeyResponse)
async def get_event_ssh_private_key(
    event_id: int,
    current_user: User = Depends(get_current_active_user),
    service: EventService = Depends(get_event_service),
    db: AsyncSession = Depends(get_db)
):
    """
    Get the SSH private key for an event (accessible by confirmed participants).

    Participants can use this key to SSH into their event instances if they
    don't want to provide their own SSH key.
    """
    event = await service.get_event(event_id)
    if not event:
        raise not_found(f"Event {event_id} not found")

    # Check if user is a confirmed participant for this event (or is admin)
    if current_user.role != "admin" and current_user.role != "sponsor":
        from sqlalchemy import select
        from app.models.event import EventParticipation

        result = await db.execute(
            select(EventParticipation).where(
                EventParticipation.user_id == current_user.id,
                EventParticipation.event_id == event_id
            )
        )
        participation = result.scalar_one_or_none()

        if not participation or participation.status != "confirmed":
            raise forbidden("You must be a confirmed participant to access this event's SSH key")

    try:
        private_key = event.get_ssh_private_key()
    except EncryptionError:
        logger.error("Event %s SSH private key could not be decrypted (check ENCRYPTION_KEY)", event.id)
        raise server_error("The event's SSH key can't be read right now. Contact an admin.")

    return EventSSHPrivateKeyResponse(
        event_id=event.id,
        event_name=event.name,
        ssh_private_key=private_key,
        has_ssh_key=bool(private_key)
    )
