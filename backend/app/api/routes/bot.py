"""Bot API routes — external Discord bot integration."""
import hashlib
import hmac
import logging
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy.orm import selectinload

from app.api.utils.validation import normalize_email
from app.config import get_settings
from app.dependencies import get_db
from app.models.event import Event, EventParticipation
from app.models.service_api_key import ServiceAPIKey
from app.models.user import User

logger = logging.getLogger(__name__)
settings = get_settings()

router = APIRouter(prefix="/api/bot", tags=["Bot"])


# ─── Auth dependency ──────────────────────────────────────────────────

async def require_service_api_key(
    request: Request,
    authorization: str = Header(...),
    db: AsyncSession = Depends(get_db),
) -> ServiceAPIKey | None:
    """Authenticate via DB-stored service API key, with env var fallback.

    Checks the Bearer token against service_api_keys table first.
    Falls back to BOT_API_KEY env var for backwards compatibility.
    Returns the ServiceAPIKey row (or None for env var auth).
    """
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Authorization header format",
        )
    raw_token = parts[1]

    # Try DB-stored key first
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    result = await db.execute(
        select(ServiceAPIKey).where(
            ServiceAPIKey.key_hash == token_hash,
            ServiceAPIKey.is_active == True,
        )
    )
    api_key = result.scalar_one_or_none()

    if api_key:
        # Check expiry
        if api_key.expires_at and api_key.expires_at < datetime.now(timezone.utc):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="API key has expired",
            )
        # Update usage tracking
        api_key.last_used_at = datetime.now(timezone.utc)
        api_key.last_used_ip = request.client.host if request.client else None
        await db.commit()
        return api_key

    # Fallback to env var
    if settings.BOT_API_KEY and hmac.compare_digest(raw_token, settings.BOT_API_KEY):
        return None

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid API key",
    )


def _check_scope(api_key: ServiceAPIKey | None, scope: str) -> None:
    """Verify the API key has the required scope (env var keys have all scopes)."""
    if api_key is None:
        return  # env var fallback — full access
    if scope not in (api_key.scopes or []):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"API key does not have '{scope}' scope",
        )


# ─── Schemas ──────────────────────────────────────────────────────────

class VerifyRequest(BaseModel):
    invite_code: str
    discord_id: str
    discord_username: str | None = None


class VerifyResponse(BaseModel):
    linked: bool
    user_email: str
    user_name: str
    message: str


class AdminLinkRequest(BaseModel):
    email: str | None = None
    user_id: int | None = None
    discord_id: str
    discord_username: str | None = None


class AdminLinkResponse(BaseModel):
    linked: bool
    user_id: int
    user_email: str
    user_name: str
    message: str


class UserUpdateRequest(BaseModel):
    discord_username: str | None = None


class UserUpdateResponse(BaseModel):
    updated: bool
    user_id: int
    message: str


class UserRoleInfo(BaseModel):
    base_type: str  # admin/sponsor/invitee
    role_name: str | None = None  # dynamic role name (e.g., "Event Staff")
    role_slug: str | None = None  # dynamic role slug


class EventParticipationInfo(BaseModel):
    event_name: str
    event_year: int
    status: str | None  # confirmed/declined/invited/no_response


class UserLookupResponse(BaseModel):
    user_id: int
    email: str
    first_name: str
    last_name: str
    discord_id: str | None
    discord_username: str | None
    role: UserRoleInfo
    participation: EventParticipationInfo | None


# ─── Routes ───────────────────────────────────────────────────────────

@router.post("/verify", response_model=VerifyResponse)
async def verify_discord_user(
    body: VerifyRequest,
    db: AsyncSession = Depends(get_db),
    api_key: ServiceAPIKey | None = Depends(require_service_api_key),
):
    """Link a Discord user to a platform user via their invite code.

    The bot sends the invite code (from /verify slash command) along with
    the Discord user's snowflake ID.  We look up the participation record
    by invite code, then set the snowflake_id on the associated user.
    """
    _check_scope(api_key, "bot.verify")

    # Find participation by invite code
    result = await db.execute(
        select(EventParticipation).where(
            EventParticipation.discord_invite_code == body.invite_code
        )
    )
    participation = result.scalar_one_or_none()

    if not participation:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invalid invite code",
        )

    # One-time use: reject if this code has already been used
    if participation.discord_invite_used_at:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This invite code has already been used",
        )

    # Load the user
    user_result = await db.execute(
        select(User).where(User.id == participation.user_id)
    )
    user = user_result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    # Check if already linked to a different Discord user
    if user.snowflake_id and user.snowflake_id != body.discord_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This account is already linked to a different Discord user",
        )

    # Link the Discord identity and mark code as verified
    user.snowflake_id = body.discord_id
    if body.discord_username:
        user.discord_username = body.discord_username
    now = datetime.now(timezone.utc)
    participation.discord_invite_used_at = now
    participation.discord_verified_at = now
    user.discord_left_at = None  # back in the server (#175)
    user.discord_left_reason = None
    await db.commit()

    logger.info(
        "Discord linked: user_id=%s discord_id=%s",
        user.id, body.discord_id,
    )

    return VerifyResponse(
        linked=True,
        user_email=user.email,
        user_name=f"{user.first_name} {user.last_name}".strip(),
        message="Discord account linked successfully",
    )


@router.get("/user/{discord_id}", response_model=UserLookupResponse)
async def lookup_user_by_discord(
    discord_id: str,
    db: AsyncSession = Depends(get_db),
    api_key: ServiceAPIKey | None = Depends(require_service_api_key),
):
    """Look up a platform user by their Discord snowflake ID.

    Returns user info, their dynamic role, and current event participation
    status.  Useful for the bot to auto-assign Discord roles based on
    platform state.
    """
    _check_scope(api_key, "bot.lookup")

    # Find user by snowflake_id, eager-load role
    result = await db.execute(
        select(User)
        .options(selectinload(User.role_obj))
        .where(User.snowflake_id == discord_id)
    )
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No linked user found for this Discord ID",
        )

    # Build role info
    role_info = UserRoleInfo(
        base_type=user.role or "invitee",
        role_name=user.role_obj.name if user.role_obj else None,
        role_slug=user.role_obj.slug if user.role_obj else None,
    )

    # Get current event participation
    participation_info = None
    event_result = await db.execute(
        select(Event)
        .where(Event.is_active == True)
        .order_by(Event.year.desc())
        .limit(1)
    )
    active_event = event_result.scalar_one_or_none()

    if active_event:
        part_result = await db.execute(
            select(EventParticipation).where(
                EventParticipation.user_id == user.id,
                EventParticipation.event_id == active_event.id,
            )
        )
        participation = part_result.scalar_one_or_none()

        participation_info = EventParticipationInfo(
            event_name=active_event.name,
            event_year=active_event.year,
            status=participation.status if participation else None,
        )

    return UserLookupResponse(
        user_id=user.id,
        email=user.email,
        first_name=user.first_name,
        last_name=user.last_name,
        discord_id=user.snowflake_id,
        discord_username=user.discord_username,
        role=role_info,
        participation=participation_info,
    )


@router.patch("/user/{discord_id}", response_model=UserUpdateResponse)
async def update_user_by_discord(
    discord_id: str,
    body: UserUpdateRequest,
    db: AsyncSession = Depends(get_db),
    api_key: ServiceAPIKey | None = Depends(require_service_api_key),
):
    """Update a platform user's Discord-related fields.

    Allows the bot to keep Discord usernames in sync when users change
    their display name on Discord.
    """
    _check_scope(api_key, "bot.update")

    result = await db.execute(
        select(User).where(User.snowflake_id == discord_id)
    )
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No linked user found for this Discord ID",
        )

    if body.discord_username is not None:
        user.discord_username = body.discord_username

    await db.commit()

    logger.info(
        "Discord user updated: user_id=%s discord_id=%s",
        user.id, discord_id,
    )

    return UserUpdateResponse(
        updated=True,
        user_id=user.id,
        message="User updated successfully",
    )


@router.post("/admin-link", response_model=AdminLinkResponse)
async def admin_link_discord(
    body: AdminLinkRequest,
    db: AsyncSession = Depends(get_db),
    api_key: ServiceAPIKey | None = Depends(require_service_api_key),
):
    """Admin override to link a Discord user to a platform user.

    Bypasses the invite code flow — looks up the user by email or user_id
    and directly sets their Discord identity.  Overwrites any existing link.
    """
    _check_scope(api_key, "bot.admin_link")

    if not body.email and not body.user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Either 'email' or 'user_id' is required",
        )

    # Look up user
    if body.user_id:
        result = await db.execute(
            select(User).where(User.id == body.user_id)
        )
    else:
        result = await db.execute(
            select(User).where(User.email_normalized == normalize_email(body.email))
        )
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    # Link (overwrite any existing Discord link)
    user.snowflake_id = body.discord_id
    if body.discord_username is not None:
        user.discord_username = body.discord_username

    # Mark invite code as used on current event participation (if exists)
    event_result = await db.execute(
        select(Event)
        .where(Event.is_active == True)
        .order_by(Event.year.desc())
        .limit(1)
    )
    active_event = event_result.scalar_one_or_none()
    if active_event:
        part_result = await db.execute(
            select(EventParticipation).where(
                EventParticipation.user_id == user.id,
                EventParticipation.event_id == active_event.id,
            )
        )
        participation = part_result.scalar_one_or_none()
        if participation:
            now = datetime.now(timezone.utc)
            if not participation.discord_invite_used_at:
                participation.discord_invite_used_at = now
            participation.discord_verified_at = now

    await db.commit()

    logger.info(
        "Admin Discord link: user_id=%s discord_id=%s",
        user.id, body.discord_id,
    )

    return AdminLinkResponse(
        linked=True,
        user_id=user.id,
        user_email=user.email,
        user_name=f"{user.first_name} {user.last_name}".strip(),
        message="Discord account linked successfully (admin override)",
    )


# ─── Invite revocation (called by the external bot after archive) ────

class PendingInviteRevocation(BaseModel):
    event_id: int
    event_year: int
    participation_id: int
    invite_code: str
    generated_at: datetime | None


class InviteRevokedResponse(BaseModel):
    nulled: bool
    message: str


@router.get(
    "/invites/pending-revocation",
    response_model=list[PendingInviteRevocation],
)
async def list_pending_invite_revocations(
    db: AsyncSession = Depends(get_db),
    api_key: ServiceAPIKey | None = Depends(require_service_api_key),
):
    """Return invite codes the bot should revoke.

    Criteria:
      - event.is_archived = True, or the participation is suspended
      - EventParticipation.discord_invite_code IS NOT NULL
      - EventParticipation.discord_verified_at IS NULL (never used)
    plus codes an admin reset replaced (discord_invite_replaced_code) that the
    bot has not revoked yet, on any event.

    The bot polls this, calls Discord's DELETE /invites/{code}, then POSTs
    back to /api/bot/invites/{code}/revoked so the platform can null the
    stored code.
    """
    _check_scope(api_key, "bot.manage_invites")

    result = await db.execute(
        select(EventParticipation, Event)
        .join(Event, Event.id == EventParticipation.event_id)
        .where(
            # Archived events, or a suspended participation (e.g. a participant
            # under 18 whose guardian consent was withdrawn).
            or_(Event.is_archived == True, EventParticipation.suspended_at.is_not(None)),
            EventParticipation.discord_invite_code.is_not(None),
            EventParticipation.discord_verified_at.is_(None),
        )
        .order_by(Event.year.desc(), EventParticipation.id)
    )

    pending = [
        PendingInviteRevocation(
            event_id=event.id,
            event_year=event.year,
            participation_id=participation.id,
            invite_code=participation.discord_invite_code,
            generated_at=participation.discord_invite_generated_at,
        )
        for participation, event in result.all()
    ]

    # Codes replaced by an admin reset, on any event, until the bot revokes them.
    replaced = await db.execute(
        select(EventParticipation, Event)
        .join(Event, Event.id == EventParticipation.event_id)
        .where(
            EventParticipation.discord_invite_replaced_code.is_not(None),
            EventParticipation.discord_invite_replaced_revoked_at.is_(None),
        )
        .order_by(Event.year.desc(), EventParticipation.id)
    )
    pending += [
        PendingInviteRevocation(
            event_id=event.id,
            event_year=event.year,
            participation_id=participation.id,
            invite_code=participation.discord_invite_replaced_code,
            generated_at=None,
        )
        for participation, event in replaced.all()
    ]
    return pending


@router.post(
    "/invites/{invite_code}/revoked",
    response_model=InviteRevokedResponse,
)
async def mark_invite_revoked(
    invite_code: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    api_key: ServiceAPIKey | None = Depends(require_service_api_key),
):
    """Bot callback: Discord invite was successfully revoked (or confirmed 404)."""
    _check_scope(api_key, "bot.manage_invites")

    result = await db.execute(
        select(EventParticipation).where(
            EventParticipation.discord_invite_code == invite_code
        )
    )
    participation = result.scalar_one_or_none()

    if participation:
        participation.discord_invite_code = None
    else:
        # A code replaced by an admin reset: keep it (so a late /created report of
        # it is still refused) and record that it is revoked.
        result = await db.execute(
            select(EventParticipation).where(
                EventParticipation.discord_invite_replaced_code == invite_code
            )
        )
        participation = result.scalars().first()
        if not participation:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No participation found with that invite code",
            )
        if participation.discord_invite_replaced_revoked_at is None:
            participation.discord_invite_replaced_revoked_at = datetime.now(timezone.utc)

    event_id = participation.event_id
    await db.commit()

    from app.services.audit_service import AuditService
    audit = AuditService(db)
    ip = request.client.host if request.client else None
    actor_name = api_key.name if api_key else "env-fallback"
    await audit.log_discord_invite_revoked(
        actor_id=None,
        invite_code=invite_code,
        event_id=event_id,
        ip_address=ip,
        user_agent=f"bot:{actor_name}",
    )

    return InviteRevokedResponse(
        nulled=True,
        message=f"Invite code {invite_code} marked revoked; DB reference cleared.",
    )


# ─── Invite creation (Cipherbot creates every invite) ────────────────

class PendingInviteCreation(BaseModel):
    participation_id: int
    event_id: int
    event_year: int
    channel_id: str
    requested_at: datetime


class InviteCreatedRequest(BaseModel):
    participation_id: int
    invite_code: str = Field(min_length=1, max_length=50)
    channel_id: str = Field(min_length=1, max_length=50)


class InviteCreatedResponse(BaseModel):
    stored: bool


PENDING_CREATION_LIMIT = 100


def _eligible_for_invite():
    """Conditions under which a participation may be given a new invite."""
    return (
        EventParticipation.discord_invite_requested_at.is_not(None),
        EventParticipation.discord_invite_code.is_(None),
        EventParticipation.suspended_at.is_(None),
        Event.is_archived == False,  # noqa: E712
        Event.discord_channel_id.is_not(None),
    )


@router.get(
    "/invites/pending-creation",
    response_model=list[PendingInviteCreation],
)
async def list_pending_invite_creations(
    db: AsyncSession = Depends(get_db),
    api_key: ServiceAPIKey | None = Depends(require_service_api_key),
):
    """Participations that need a Discord invite, oldest request first (max 100).

    The bot creates each invite ({"max_uses": 1, "unique": true, "max_age": 0})
    and reports it to POST /api/bot/invites/created.
    """
    _check_scope(api_key, "bot.manage_invites")

    result = await db.execute(
        select(EventParticipation, Event)
        .join(Event, Event.id == EventParticipation.event_id)
        .where(*_eligible_for_invite())
        .order_by(EventParticipation.discord_invite_requested_at, EventParticipation.id)
        .limit(PENDING_CREATION_LIMIT)
    )
    return [
        PendingInviteCreation(
            participation_id=participation.id,
            event_id=event.id,
            event_year=event.year,
            channel_id=event.discord_channel_id,
            requested_at=participation.discord_invite_requested_at,
        )
        for participation, event in result.all()
    ]


def _not_stored(reason: str, detail: str) -> JSONResponse:
    # 409 tells the bot to delete the invite it made: only ever sent when the
    # code was NOT stored.
    return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={"detail": detail, "reason": reason})


@router.post(
    "/invites/created",
    response_model=InviteCreatedResponse,
    responses={409: {"description": "Not stored; the bot deletes the invite"},
               404: {"description": "Unknown participation; the bot deletes the invite"}},
)
async def mark_invite_created(
    body: InviteCreatedRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    api_key: ServiceAPIKey | None = Depends(require_service_api_key),
):
    """Bot callback: it created a Discord invite for this participation.

    The bot retries the same report until it gets a definite answer, possibly
    hours later, so:
      - the code this participation already stores → 200, whatever has changed
        since (revocation of an invite that is no longer wanted is the
        pending-revocation flow's job);
      - 409 / 404 only when the code is not stored (the bot then deletes it);
      - 200 only after the commit.
    """
    _check_scope(api_key, "bot.manage_invites")

    result = await db.execute(
        select(EventParticipation, Event)
        .join(Event, Event.id == EventParticipation.event_id)
        .where(EventParticipation.id == body.participation_id)
        .with_for_update(of=EventParticipation)  # serialize concurrent retries
    )
    row = result.first()
    if row is None:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown participation")
    participation, event = row

    if participation.discord_invite_code == body.invite_code:
        await db.rollback()
        return InviteCreatedResponse(stored=True)  # retry of a report already stored

    reason = None
    if participation.discord_invite_code is not None:
        reason, detail = "already_has_invite", "This participation already has a different invite"
    elif body.invite_code == participation.discord_invite_replaced_code:
        reason, detail = "no_longer_eligible", "This invite was replaced by an admin reset"
    elif (
        participation.discord_invite_requested_at is None
        or participation.suspended_at is not None
        or event.is_archived
        or not event.discord_channel_id
    ):
        reason, detail = "no_longer_eligible", "This participation no longer needs an invite"
    elif body.channel_id != event.discord_channel_id:
        reason, detail = "no_longer_eligible", "The event's Discord channel has changed"
    if reason:
        await db.rollback()
        return _not_stored(reason, detail)

    now = datetime.now(timezone.utc)
    participation.discord_invite_code = body.invite_code
    participation.discord_invite_generated_at = now
    participation.discord_invite_used_at = None
    participation.discord_invite_requested_at = None

    from app.models.audit_log import AuditLog
    actor_name = api_key.name if api_key else "env-fallback"
    # Same transaction as the code, so a 200 means both were written.
    db.add(AuditLog(
        action="DISCORD_INVITE_CREATED",
        resource_type="INVITE",
        resource_id=participation.id,
        details={"participation_id": participation.id, "event_id": event.id, "invite_code": body.invite_code},
        ip_address=request.client.host if request.client else None,
        user_agent=f"bot:{actor_name}",
    ))
    await db.commit()  # a failure here raises → 500, nothing stored, the bot retries
    return InviteCreatedResponse(stored=True)


# ─── Verified-role reconciliation roster ─────────────────────────────

class VerifiedRosterResponse(BaseModel):
    active_event: dict | None  # {id, year, name} or null between seasons
    verified_discord_ids: list[str]
    count: int


@router.get("/verified-roster", response_model=VerifiedRosterResponse)
async def verified_roster(
    db: AsyncSession = Depends(get_db),
    api_key: ServiceAPIKey | None = Depends(require_service_api_key),
):
    """Snowflake IDs that SHOULD currently hold the verified Discord role.

    Definition: users linked to Discord (snowflake_id set) who have verified
    (discord_verified_at) for the currently ACTIVE event. The bot reconciles
    the role against this set — removing it from anyone holding it who isn't
    listed, optionally adding it to listed members who lack it.

    When there is NO active event (e.g. between seasons after an archive),
    active_event is null and the list is empty — the bot treats that as a
    legitimate signal to clear the role for everyone. A failed call (non-200)
    must NOT be treated that way; the bot skips reconciliation on error so a
    transient outage can't strip every verified member.
    """
    _check_scope(api_key, "bot.manage_roles")

    active_event = (
        await db.execute(
            select(Event)
            .where(Event.is_active == True)  # noqa: E712
            .order_by(Event.year.desc())
            .limit(1)
        )
    ).scalar_one_or_none()

    if active_event is None:
        return VerifiedRosterResponse(
            active_event=None, verified_discord_ids=[], count=0
        )

    rows = (
        await db.execute(
            select(User.snowflake_id)
            .join(EventParticipation, EventParticipation.user_id == User.id)
            .where(
                EventParticipation.event_id == active_event.id,
                EventParticipation.discord_verified_at.is_not(None),
                User.snowflake_id.is_not(None),
                User.is_active == True,  # noqa: E712  deactivated users lose the role (#52)
            )
        )
    ).scalars().all()

    ids = [s for s in rows if s]
    return VerifiedRosterResponse(
        active_event={
            "id": active_event.id,
            "year": active_event.year,
            "name": active_event.name,
        },
        verified_discord_ids=ids,
        count=len(ids),
    )


# ─── Role roster (#52) ───────────────────────────────────────────────

class RoleRosterMember(BaseModel):
    discord_id: str
    role_ids: list[str]


class RoleRosterResponse(BaseModel):
    generated_at: datetime
    active_event: dict | None  # {id, year, name} or null between seasons
    managed_role_ids: list[str]
    members: list[RoleRosterMember]
    count: int


@router.get("/role-roster", response_model=RoleRosterResponse)
async def role_roster(
    db: AsyncSession = Depends(get_db),
    api_key: ServiceAPIKey | None = Depends(require_service_api_key),
):
    """Discord role IDs each linked, active user should hold.

    managed_role_ids are the active platform-managed Discord roles. For each,
    the bot adds the role to listed members who should hold it and removes it
    from everyone else. Discord roles not listed are never touched. A user
    absent from members holds no managed role.

    Same failure contract as verified-roster: a non-200 response must not be
    reconciled, or a transient outage would strip everyone's roles.
    """
    _check_scope(api_key, "bot.manage_roles")
    from app.services import discord_role_service as drs

    m = await drs.compute(db, linked_only=True)
    members = [
        RoleRosterMember(discord_id=m.users[uid].snowflake_id, role_ids=m.role_ids_for(uid))
        for uid in sorted(m.held)
    ]
    return RoleRosterResponse(
        generated_at=datetime.now(timezone.utc),
        active_event=(
            {"id": m.event.id, "year": m.event.year, "name": m.event.name} if m.event else None
        ),
        managed_role_ids=sorted(r.discord_role_id for r in m.roles),
        members=members,
        count=len(members),
    )


# ─── Linked roster (#162) ────────────────────────────────────────────

class LinkedRosterResponse(BaseModel):
    generated_at: datetime
    discord_ids: list[str]
    count: int


@router.get("/linked-roster", response_model=LinkedRosterResponse)
async def linked_roster(
    db: AsyncSession = Depends(get_db),
    api_key: ServiceAPIKey | None = Depends(require_service_api_key),
):
    """Discord IDs of every active user linked to a portal account.

    Covers all events and roles, not just the active event. Deactivated users
    are left out, so the bot counts them as unlinked; deleted users have no row.
    The bot's /prune uses this for "in the guild but not linked".

    Same failure contract as the other rosters: a non-200 response must be
    read as "don't prune", never as an empty list.
    """
    _check_scope(api_key, "bot.manage_roles")

    rows = (
        await db.execute(
            select(User.snowflake_id).where(
                User.snowflake_id.is_not(None),
                User.snowflake_id != "",
                User.is_active == True,  # noqa: E712
            )
        )
    ).scalars().all()

    ids = sorted(set(rows))
    return LinkedRosterResponse(
        generated_at=datetime.now(timezone.utc),
        discord_ids=ids,
        count=len(ids),
    )



# ─── Members leaving and rejoining the server (#175) ─────────────────

class MemberLeftRequest(BaseModel):
    discord_id: str = Field(min_length=1, max_length=32)
    reason: Literal["left", "kicked", "pruned", "banned"] = "left"


class MemberJoinedRequest(BaseModel):
    discord_id: str = Field(min_length=1, max_length=32)


class MembershipResponse(BaseModel):
    recorded: bool  # False: no portal account is linked to this Discord ID


async def _linked_user(db: AsyncSession, discord_id: str) -> User | None:
    return (await db.execute(
        select(User).where(User.snowflake_id == discord_id).order_by(User.id).limit(1)
    )).scalar_one_or_none()


def _membership_audit(db: AsyncSession, action: str, user: User, request: Request,
                      api_key: ServiceAPIKey | None, details: dict) -> None:
    from app.models.audit_log import AuditLog
    actor_name = api_key.name if api_key else "env-fallback"
    db.add(AuditLog(
        action=action, resource_type="USER", resource_id=user.id,
        details={"user_id": user.id, **details},
        ip_address=request.client.host if request.client else None,
        user_agent=f"bot:{actor_name}",
    ))


@router.post("/member-left", response_model=MembershipResponse)
async def member_left(
    body: MemberLeftRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    api_key: ServiceAPIKey | None = Depends(require_service_api_key),
):
    """The bot reports that a member left the guild (left, kicked, pruned, banned).

    Records it on the linked portal user, so their portal offers a Rejoin
    button instead of "Discord Linked". The link itself is kept: they get
    their roles back on rejoining without another /verify.

    Idempotent; a repeat report updates the reason. An unlinked Discord ID
    returns 200 with recorded=false (nothing to do, don't retry).
    """
    _check_scope(api_key, "bot.update")
    user = await _linked_user(db, body.discord_id)
    if user is None:
        return MembershipResponse(recorded=False)
    if user.discord_left_at is None or user.discord_left_reason != body.reason:
        user.discord_left_at = user.discord_left_at or datetime.now(timezone.utc)
        user.discord_left_reason = body.reason
        _membership_audit(db, "DISCORD_MEMBER_LEFT", user, request, api_key, {"reason": body.reason})
        await db.commit()
    return MembershipResponse(recorded=True)


@router.post("/member-joined", response_model=MembershipResponse)
async def member_joined(
    body: MemberJoinedRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    api_key: ServiceAPIKey | None = Depends(require_service_api_key),
):
    """The bot reports that a member joined the guild: clears a recorded leave.

    recorded=false when no portal account is linked to this Discord ID.
    """
    _check_scope(api_key, "bot.update")
    user = await _linked_user(db, body.discord_id)
    if user is None:
        return MembershipResponse(recorded=False)
    if user.discord_left_at is not None:
        reason = user.discord_left_reason
        user.discord_left_at = None
        user.discord_left_reason = None
        _membership_audit(db, "DISCORD_MEMBER_REJOINED", user, request, api_key, {"previous_reason": reason})
        await db.commit()
    return MembershipResponse(recorded=True)
