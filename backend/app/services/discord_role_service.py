"""Who should hold each platform-managed Discord role (#52).

A user holds an active DiscordRole when its rule matches them or an admin
assigned it to them by hand (for event-scoped roles: assigned for the active
event). Deactivated users hold none. Everything is computed in a fixed number
of queries, whatever the number of users.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.discord_role import DiscordRole, DiscordRoleAssignment, DiscordRoleScope
from app.models.event import Event, EventParticipation, ParticipationStatus
from app.models.role import Role
from app.models.user import User

SNOWFLAKE_RE = re.compile(r"^\d{15,25}$")
EVENT_STATUSES = tuple(s.value for s in ParticipationStatus)


async def active_event(db: AsyncSession) -> Optional[Event]:
    return (await db.execute(
        select(Event).where(Event.is_active == True).order_by(Event.year.desc()).limit(1)  # noqa: E712
    )).scalar_one_or_none()


async def normalize_rule(db: AsyncSession, rule: Optional[dict]) -> Optional[dict]:
    """Validate a rule and drop empty fields. None/{} means manual-only.
    Raises ValueError with a message fit for the admin."""
    if not rule:
        return None
    unknown = set(rule) - {"event_statuses", "any_event_statuses", "verified", "platform_role_ids"}
    if unknown:
        raise ValueError(f"Unknown rule field(s): {', '.join(sorted(unknown))}")
    out: dict = {}
    statuses = rule.get("event_statuses") or []
    bad = [s for s in statuses if s not in EVENT_STATUSES]
    if bad:
        raise ValueError(f"Unknown event status(es): {', '.join(map(str, bad))}")
    if statuses:
        out["event_statuses"] = sorted(set(statuses))
    # Any event, past or current, archived ones included (#170): a baseline that
    # lasts between events, unlike event_statuses (active event only).
    any_statuses = rule.get("any_event_statuses") or []
    bad = [s for s in any_statuses if s not in EVENT_STATUSES]
    if bad:
        raise ValueError(f"Unknown event status(es): {', '.join(map(str, bad))}")
    if any_statuses:
        out["any_event_statuses"] = sorted(set(any_statuses))
    verified = rule.get("verified")
    if verified not in (None, True, False):
        raise ValueError("verified must be true or false")
    if verified:
        out["verified"] = True
    role_ids = rule.get("platform_role_ids") or []
    if role_ids:
        if not all(isinstance(i, int) and not isinstance(i, bool) for i in role_ids):
            raise ValueError("platform_role_ids must be role ids")
        found = set((await db.execute(select(Role.id).where(Role.id.in_(role_ids)))).scalars().all())
        missing = sorted(set(role_ids) - found)
        if missing:
            raise ValueError(f"Unknown platform role id(s): {', '.join(map(str, missing))}")
        out["platform_role_ids"] = sorted(set(role_ids))
    return out or None


def rule_matches(rule: Optional[dict], participation: Optional[EventParticipation],
                 platform_role_id: Optional[int],
                 any_event_statuses: frozenset[str] = frozenset()) -> bool:
    """any_event_statuses: the statuses the user has for any event."""
    if not rule:
        return False
    statuses = rule.get("event_statuses")
    if statuses and (participation is None or participation.status not in statuses):
        return False
    wanted = rule.get("any_event_statuses")
    if wanted and not any_event_statuses.intersection(wanted):
        return False
    if rule.get("verified") and (participation is None or participation.discord_verified_at is None):
        return False
    role_ids = rule.get("platform_role_ids")
    if role_ids and platform_role_id not in role_ids:
        return False
    return True


@dataclass
class Membership:
    by_rule: bool = False
    manual: bool = False


@dataclass
class Memberships:
    event: Optional[Event]
    roles: list[DiscordRole]
    users: dict[int, User]
    # user_id -> DiscordRole.id -> Membership
    held: dict[int, dict[int, Membership]] = field(default_factory=dict)

    def role_ids_for(self, user_id: int) -> list[str]:
        by_pk = {r.id: r.discord_role_id for r in self.roles}
        return sorted(by_pk[pk] for pk in self.held.get(user_id, {}))


async def compute(db: AsyncSession, *, linked_only: bool, role_ids: Optional[list[int]] = None) -> Memberships:
    """Memberships of active users in active Discord roles (optionally only
    the given DiscordRole ids, and only users linked to Discord)."""
    event = await active_event(db)
    q = select(DiscordRole).where(DiscordRole.is_active == True)  # noqa: E712
    if role_ids is not None:
        q = q.where(DiscordRole.id.in_(role_ids))
    roles = list((await db.execute(q.order_by(DiscordRole.name))).scalars().all())
    result = Memberships(event=event, roles=roles, users={})
    if not roles:
        return result

    uq = select(User).where(User.is_active == True)  # noqa: E712
    if linked_only:
        uq = uq.where(User.snowflake_id.is_not(None))
    ruled = [r for r in roles if r.rule]
    role_pks = [r.id for r in roles]

    # Manual assignments that apply now.
    scope_ok = [and_(DiscordRoleAssignment.event_id.is_(None),
                     DiscordRole.scope == DiscordRoleScope.PERSISTENT)]
    if event is not None:
        scope_ok.append(and_(DiscordRoleAssignment.event_id == event.id,
                             DiscordRole.scope == DiscordRoleScope.EVENT))
    manual = (await db.execute(
        select(DiscordRoleAssignment.user_id, DiscordRoleAssignment.discord_role_id)
        .join(DiscordRole, DiscordRole.id == DiscordRoleAssignment.discord_role_id)
        .where(DiscordRoleAssignment.discord_role_id.in_(role_pks), or_(*scope_ok))
    )).all()

    # Users to consider: everyone when some rule may match, else just the assigned.
    if not ruled:
        uq = uq.where(User.id.in_({u for u, _ in manual} or {-1}))
    users = {u.id: u for u in (await db.execute(uq)).scalars().all()}
    result.users = users

    for user_id, role_pk in manual:
        if user_id in users:
            result.held.setdefault(user_id, {}).setdefault(role_pk, Membership()).manual = True

    if ruled and users:
        participations: dict[int, EventParticipation] = {}
        if event is not None:
            participations = {p.user_id: p for p in (await db.execute(
                select(EventParticipation).where(EventParticipation.event_id == event.id)
            )).scalars().all()}
        # Users without role_id fall back to the system role of their base type,
        # the same precedence permissions use.
        system = {r.base_type: r.id for r in (await db.execute(
            select(Role).where(Role.is_system == True)  # noqa: E712
        )).scalars().all()}
        # Statuses held for any event, for any_event_statuses rules: one query.
        any_wanted = sorted({s for r in ruled for s in (r.rule or {}).get("any_event_statuses", [])})
        any_held: dict[int, set[str]] = {}
        if any_wanted:
            rows = (await db.execute(
                select(EventParticipation.user_id, EventParticipation.status)
                .where(EventParticipation.status.in_(any_wanted),
                       EventParticipation.user_id.in_(select(uq.subquery().c.id)))
                .distinct()
            )).all()
            for uid, status in rows:
                any_held.setdefault(uid, set()).add(status)
        for user in users.values():
            platform_role_id = user.role_id or system.get(user.role or "invitee")
            part = participations.get(user.id)
            held = frozenset(any_held.get(user.id, ()))
            for role in ruled:
                if rule_matches(role.rule, part, platform_role_id, held):
                    result.held.setdefault(user.id, {}).setdefault(role.id, Membership()).by_rule = True
    return result
