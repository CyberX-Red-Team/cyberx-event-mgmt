"""Admin API for platform-managed Discord roles (#52).

Discord roles are labels on users, separate from platform permission roles.
A label is held by rule (automatic, can't be removed by hand) and/or by hand
assignment (per event for event-scoped labels). The bot reconciles Discord
against GET /api/bot/role-roster.
"""
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.utils.request import extract_client_metadata
from app.api.utils.validation import normalize_email
from app.dependencies import get_db, require_permission
from app.models.discord_role import DiscordRole, DiscordRoleAssignment, DiscordRoleScope
from app.models.user import User
from app.services import discord_role_service as drs
from app.services.audit_service import AuditService

router = APIRouter(prefix="/api/admin/discord-roles", tags=["Admin - Discord Roles"])

MAX_BULK = 1000


class DiscordRoleRule(BaseModel):
    event_statuses: list[str] = Field(default_factory=list)  # for the active event
    any_event_statuses: list[str] = Field(default_factory=list)  # for any event (#170)
    verified: bool = False
    platform_role_ids: list[int] = Field(default_factory=list)
    # Other labels (discord_roles.id), #179: they filter rule matches only.
    require_label_ids: list[int] = Field(default_factory=list)  # holds at least one
    exclude_label_ids: list[int] = Field(default_factory=list)  # holds none


COLOR_PATTERN = "^#[0-9a-fA-F]{6}$"


class DiscordRoleIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    discord_role_id: str = Field(..., max_length=32)
    description: Optional[str] = Field(None, max_length=500)
    color: Optional[str] = Field(None, pattern=COLOR_PATTERN)
    scope: str = Field(DiscordRoleScope.EVENT, pattern="^(event|persistent)$")
    rule: Optional[DiscordRoleRule] = None
    is_active: bool = True


class DiscordRoleUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    discord_role_id: Optional[str] = Field(None, max_length=32)
    description: Optional[str] = Field(None, max_length=500)
    color: Optional[str] = Field(None, pattern=COLOR_PATTERN)
    scope: Optional[str] = Field(None, pattern="^(event|persistent)$")
    rule: Optional[DiscordRoleRule] = None
    clear_rule: bool = False
    clear_color: bool = False
    is_active: Optional[bool] = None


class AssignRequest(BaseModel):
    user_ids: list[int] = Field(default_factory=list, max_length=MAX_BULK)
    emails: list[str] = Field(default_factory=list, max_length=MAX_BULK)


class UnassignRequest(BaseModel):
    user_ids: list[int] = Field(..., min_length=1, max_length=MAX_BULK)


def _out(role: DiscordRole, members: int = 0, linked: int = 0) -> dict:
    return {
        "id": role.id, "name": role.name, "discord_role_id": role.discord_role_id,
        "description": role.description, "color": role.color, "scope": role.scope, "rule": role.rule,
        "is_active": role.is_active, "member_count": members, "linked_member_count": linked,
    }


def _check_snowflake(value: str) -> str:
    value = value.strip()
    if not drs.SNOWFLAKE_RE.match(value):
        raise HTTPException(status_code=422, detail="Discord role ID must be the role's numeric ID "
                                                    "(Server Settings → Roles → Copy Role ID).")
    return value


async def _get_role(db: AsyncSession, role_id: int) -> DiscordRole:
    role = await db.get(DiscordRole, role_id)
    if role is None:
        raise HTTPException(status_code=404, detail="Discord role not found")
    return role


async def _unique_snowflake(db: AsyncSession, snowflake: str, exclude_id: Optional[int] = None) -> None:
    q = select(DiscordRole.id).where(DiscordRole.discord_role_id == snowflake)
    if exclude_id is not None:
        q = q.where(DiscordRole.id != exclude_id)
    if (await db.execute(q)).first():
        raise HTTPException(status_code=409, detail="Another label already uses that Discord role ID")


async def _audit(db, request, user, action, role_id, details):
    ip, ua = extract_client_metadata(request)
    await AuditService(db).log(action=action, user_id=user.id, resource_type="DISCORD_ROLE",
                               resource_id=role_id, details=details, ip_address=ip, user_agent=ua)


def _rule_dict(rule: Optional[DiscordRoleRule]) -> Optional[dict]:
    return rule.model_dump() if rule else None


async def _normalized_rule(db, rule, self_id=None):
    try:
        return await drs.normalize_rule(db, _rule_dict(rule), self_id=self_id)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


# ─── Labels ──────────────────────────────────────────────────────────

@router.get("/platform-roles")
async def platform_roles(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("discord.manage")),
):
    """Platform roles a label rule can refer to (id, name, base type)."""
    from app.models.role import Role
    roles = (await db.execute(select(Role).order_by(Role.is_system.desc(), Role.name))).scalars().all()
    return [{"id": r.id, "name": r.name, "base_type": r.base_type} for r in roles]


@router.get("")
async def list_discord_roles(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("discord.manage")),
):
    """All labels with how many active users hold each (and how many are linked to Discord)."""
    roles = (await db.execute(select(DiscordRole).order_by(DiscordRole.name))).scalars().all()
    m = await drs.compute(db, linked_only=False)
    members: dict[int, int] = {}
    linked: dict[int, int] = {}
    for user_id, held in m.held.items():
        for pk in held:
            members[pk] = members.get(pk, 0) + 1
            if m.users[user_id].snowflake_id:
                linked[pk] = linked.get(pk, 0) + 1
    return {
        "active_event": {"id": m.event.id, "name": m.event.name, "year": m.event.year} if m.event else None,
        "roles": [_out(r, members.get(r.id, 0), linked.get(r.id, 0)) for r in roles],
    }


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_discord_role(
    data: DiscordRoleIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("discord.manage")),
):
    snowflake = _check_snowflake(data.discord_role_id)
    await _unique_snowflake(db, snowflake)
    role = DiscordRole(
        name=data.name.strip(), discord_role_id=snowflake, description=data.description,
        color=data.color.lower() if data.color else None,
        scope=data.scope, rule=await _normalized_rule(db, data.rule), is_active=data.is_active,
    )
    db.add(role)
    await db.flush()
    await _audit(db, request, current_user, "DISCORD_ROLE_CREATE", role.id,
                 {"name": role.name, "discord_role_id": snowflake, "scope": role.scope, "rule": role.rule})
    return _out(role)


@router.put("/{role_id}")
async def update_discord_role(
    role_id: int,
    data: DiscordRoleUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("discord.manage")),
):
    role = await _get_role(db, role_id)
    changes: dict = {}
    if data.name is not None:
        changes["name"] = data.name.strip()
    if data.discord_role_id is not None:
        snowflake = _check_snowflake(data.discord_role_id)
        await _unique_snowflake(db, snowflake, exclude_id=role.id)
        changes["discord_role_id"] = snowflake
    if data.description is not None:
        changes["description"] = data.description
    if data.clear_color:
        changes["color"] = None
    elif data.color is not None:
        changes["color"] = data.color.lower()
    if data.scope is not None and data.scope != role.scope:
        # Assignments are stored per event or not at all; switching would
        # silently reinterpret them.
        has_assignments = (await db.execute(
            select(func.count()).select_from(DiscordRoleAssignment)
            .where(DiscordRoleAssignment.discord_role_id == role.id)
        )).scalar()
        if has_assignments:
            raise HTTPException(status_code=409, detail="Remove this label's hand assignments before changing its scope.")
        changes["scope"] = data.scope
    if data.clear_rule:
        changes["rule"] = None
    elif data.rule is not None:
        changes["rule"] = await _normalized_rule(db, data.rule, self_id=role.id)
    if data.is_active is not None:
        changes["is_active"] = data.is_active
    for k, v in changes.items():
        setattr(role, k, v)
    if changes:
        await _audit(db, request, current_user, "DISCORD_ROLE_UPDATE", role.id, {"changes": changes})
    return _out(role)


@router.delete("/{role_id}")
async def delete_discord_role(
    role_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("discord.manage")),
):
    """Delete a label and its assignments. The bot stops managing the Discord
    role and leaves it as it is; to take it off everyone first, remove its rule
    and assignments and let the bot reconcile. Refused while other labels'
    rules refer to it (#179)."""
    role = await _get_role(db, role_id)
    referencing = await drs.labels_referencing(db, role.id)
    if referencing:
        names = ", ".join(f"{r.name} (#{r.id})" for r in referencing)
        raise HTTPException(status_code=409, detail=f"Other labels' rules refer to this label. "
                                                    f"Remove it from the rules of: {names}.")
    details = {"name": role.name, "discord_role_id": role.discord_role_id}
    await db.execute(delete(DiscordRoleAssignment).where(DiscordRoleAssignment.discord_role_id == role.id))
    await db.delete(role)
    await _audit(db, request, current_user, "DISCORD_ROLE_DELETE", role_id, details)
    return {"deleted": True}


@router.get("/{role_id}/members")
async def list_members(
    role_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("discord.manage")),
):
    """Active users holding the label now, and whether by rule, by hand or both."""
    role = await _get_role(db, role_id)
    m = await drs.compute(db, linked_only=False, role_ids=[role.id]) if role.is_active else None
    members = []
    if m:
        for user_id, held in m.held.items():
            mem = held[role.id]
            u = m.users[user_id]
            members.append({
                "user_id": u.id, "email": u.email, "first_name": u.first_name, "last_name": u.last_name,
                "linked": bool(u.snowflake_id), "by_rule": mem.by_rule, "manual": mem.manual,
            })
    members.sort(key=lambda x: ((x["last_name"] or "").lower(), (x["first_name"] or "").lower()))
    return {"role": _out(role, len(members), sum(1 for x in members if x["linked"])), "members": members}


# ─── Hand assignment (tagging) ───────────────────────────────────────

async def _assignment_event_id(db: AsyncSession, role: DiscordRole) -> Optional[int]:
    if role.scope == DiscordRoleScope.PERSISTENT:
        return None
    event = await drs.active_event(db)
    if event is None:
        raise HTTPException(status_code=409, detail="There's no active event; event labels can't be assigned now.")
    return event.id


def _scope_filter(event_id: Optional[int]):
    return (DiscordRoleAssignment.event_id.is_(None) if event_id is None
            else DiscordRoleAssignment.event_id == event_id)


@router.post("/{role_id}/assign")
async def assign(
    role_id: int,
    data: AssignRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("discord.manage")),
):
    """Tag users with the label by id and/or email (for event labels: for the active event)."""
    role = await _get_role(db, role_id)
    event_id = await _assignment_event_id(db, role)
    ids = set(data.user_ids)
    not_found: list[str] = []
    if data.emails:
        wanted = {normalize_email(e): e for e in data.emails if e and e.strip()}
        rows = (await db.execute(
            select(User.id, User.email_normalized).where(User.email_normalized.in_(list(wanted)))
        )).all()
        ids |= {r.id for r in rows}
        not_found = sorted(e for n, e in wanted.items() if n not in {r.email_normalized for r in rows})
    existing_users = set((await db.execute(select(User.id).where(User.id.in_(ids or {-1})))).scalars().all())
    missing_ids = sorted(ids - existing_users)
    already = set((await db.execute(
        select(DiscordRoleAssignment.user_id).where(
            DiscordRoleAssignment.discord_role_id == role.id, _scope_filter(event_id),
            DiscordRoleAssignment.user_id.in_(existing_users or {-1}),
        )
    )).scalars().all())
    added = sorted(existing_users - already)
    for uid in added:
        db.add(DiscordRoleAssignment(discord_role_id=role.id, user_id=uid, event_id=event_id,
                                     assigned_by_user_id=current_user.id))
    if added:
        await _audit(db, request, current_user, "DISCORD_ROLE_ASSIGN", role.id,
                     {"name": role.name, "event_id": event_id, "user_ids": added})
    return {"added": added, "already_assigned": sorted(already),
            "not_found_emails": not_found, "not_found_user_ids": missing_ids}


@router.post("/{role_id}/unassign")
async def unassign(
    role_id: int,
    data: UnassignRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("discord.manage")),
):
    """Remove hand assignments (for event labels: the active event's). Users
    the rule matches keep the label."""
    role = await _get_role(db, role_id)
    event_id = await _assignment_event_id(db, role)
    removed = sorted((await db.execute(
        select(DiscordRoleAssignment.user_id).where(
            DiscordRoleAssignment.discord_role_id == role.id, _scope_filter(event_id),
            DiscordRoleAssignment.user_id.in_(data.user_ids),
        )
    )).scalars().all())
    if removed:
        await db.execute(delete(DiscordRoleAssignment).where(
            DiscordRoleAssignment.discord_role_id == role.id, _scope_filter(event_id),
            DiscordRoleAssignment.user_id.in_(removed),
        ))
        await _audit(db, request, current_user, "DISCORD_ROLE_UNASSIGN", role.id,
                     {"name": role.name, "event_id": event_id, "user_ids": removed})
    return {"removed": removed}


@router.get("/by-user")
async def labels_for_users(
    user_ids: str = Query(..., description="Comma-separated user ids"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("discord.manage")),
):
    """Labels each user holds now, for showing tags on user lists."""
    try:
        wanted = {int(x) for x in user_ids.split(",") if x.strip()}
    except ValueError:
        raise HTTPException(status_code=422, detail="user_ids must be comma-separated integers")
    if len(wanted) > MAX_BULK:
        raise HTTPException(status_code=422, detail=f"At most {MAX_BULK} users per request")
    m = await drs.compute(db, linked_only=False)
    by_pk = {r.id: r for r in m.roles}
    out: dict[str, list] = {str(uid): [] for uid in wanted}
    for uid in wanted:
        for pk, mem in m.held.get(uid, {}).items():
            r = by_pk[pk]
            out[str(uid)].append({"id": r.id, "name": r.name, "color": r.color, "scope": r.scope,
                                  "by_rule": mem.by_rule, "manual": mem.manual})
        out[str(uid)].sort(key=lambda x: x["name"].lower())
    return {"labels": out}
