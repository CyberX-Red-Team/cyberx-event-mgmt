"""Who should hold each platform-managed Discord role (#52).

A user holds an active DiscordRole when its rule matches them or an admin
assigned it to them by hand (for event-scoped roles: assigned for the active
event). Deactivated users hold none. Everything is computed in a fixed number
of queries, whatever the number of users.

A rule can also depend on other labels (#179): exclude_label_ids drops a rule
match when the user holds any of them, require_label_ids keeps it only when
the user holds at least one. "Holds" is the other label's final membership, so
labels are computed in dependency order; cycles are refused when a rule is
saved. These conditions filter rule matches only: hand assignments always win.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Optional

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.discord_role import DiscordRole, DiscordRoleAssignment, DiscordRoleScope
from app.models.event import Event, EventParticipation, ParticipationStatus
from app.models.role import Role
from app.models.user import User

logger = logging.getLogger(__name__)

SNOWFLAKE_RE = re.compile(r"^\d{15,25}$")
EVENT_STATUSES = tuple(s.value for s in ParticipationStatus)
LABEL_FIELDS = ("require_label_ids", "exclude_label_ids")


def label_refs(rule: Optional[dict]) -> set[int]:
    """Label ids a rule's conditions refer to."""
    rule = rule or {}
    return {i for f in LABEL_FIELDS for i in rule.get(f) or []}


def _path_back(graph: dict[int, set[int]], start: int) -> Optional[list[int]]:
    """A path start -> ... -> start through graph's edges, or None."""
    stack = [(start, [start])]
    seen: set[int] = set()
    while stack:
        node, path = stack.pop()
        for nxt in sorted(graph.get(node, ())):
            if nxt == start:
                return path + [start]
            if nxt not in seen:
                seen.add(nxt)
                stack.append((nxt, path + [nxt]))
    return None


async def active_event(db: AsyncSession) -> Optional[Event]:
    return (await db.execute(
        select(Event).where(Event.is_active == True).order_by(Event.year.desc()).limit(1)  # noqa: E712
    )).scalar_one_or_none()


async def normalize_rule(db: AsyncSession, rule: Optional[dict],
                         self_id: Optional[int] = None) -> Optional[dict]:
    """Validate a rule and drop empty fields. None/{} means manual-only.
    self_id: the label the rule belongs to (None for a new label), for the
    self-reference and cycle checks. Raises ValueError with a message fit for
    the admin."""
    if not rule:
        return None
    unknown = set(rule) - {"event_statuses", "any_event_statuses", "verified", "platform_role_ids", *LABEL_FIELDS}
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
    await _normalize_label_conditions(db, rule, out, self_id)
    return out or None


async def _normalize_label_conditions(db: AsyncSession, rule: dict, out: dict, self_id: Optional[int]) -> None:
    for f in LABEL_FIELDS:
        ids = rule.get(f) or []
        if not ids:
            continue
        if not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
            raise ValueError(f"{f} must be label ids")
        out[f] = sorted(set(ids))
    referenced = label_refs(out)
    if not referenced:
        return
    if self_id is not None and self_id in referenced:
        raise ValueError("A label's rule can't refer to the label itself")
    both = set(out.get("require_label_ids", [])) & set(out.get("exclude_label_ids", []))
    if both:
        raise ValueError(f"Label id(s) both required and excluded: {', '.join(map(str, sorted(both)))}")
    # Every label, inactive ones included: reactivating one mustn't bring a cycle to life.
    labels = {r.id: r for r in (await db.execute(select(DiscordRole.id, DiscordRole.name, DiscordRole.rule))).all()}
    missing = sorted(referenced - set(labels))
    if missing:
        raise ValueError(f"Unknown label id(s): {', '.join(map(str, missing))}")
    if self_id is None:
        return  # a new label isn't referenced by anything yet, so it can't close a cycle
    # Saved rules are acyclic, so a new cycle must pass through this label.
    graph = {pk: label_refs(r.rule) for pk, r in labels.items()}
    graph[self_id] = referenced
    cycle = _path_back(graph, self_id)
    if cycle:
        names = " → ".join(labels[pk].name if pk in labels else f"#{pk}" for pk in cycle)
        raise ValueError(f"Label conditions would form a cycle: {names}")


async def labels_referencing(db: AsyncSession, label_id: int) -> list[DiscordRole]:
    """Labels whose rule conditions refer to label_id (checked in Python, not
    with a JSON predicate, so SQLite and PostgreSQL behave the same)."""
    rows = (await db.execute(select(DiscordRole).where(DiscordRole.rule.is_not(None))
                             .order_by(DiscordRole.name))).scalars().all()
    return [r for r in rows if r.id != label_id and label_id in label_refs(r.rule)]


def dependency_order(roles: list[DiscordRole]) -> tuple[list[DiscordRole], set[int]]:
    """roles ordered so that each comes after the labels its rule refers to
    (references to labels outside roles are ignored), and the ids of labels
    caught in a cycle, which can only come from data edited outside the API."""
    by_id = {r.id: r for r in roles}
    deps = {r.id: label_refs(r.rule) & set(by_id) for r in roles}
    done: set[int] = set()
    ordered: list[DiscordRole] = []
    pending = list(roles)  # already sorted by name: keeps the order stable
    while pending:
        ready = [r for r in pending if deps[r.id] <= done]
        if not ready:
            break
        for r in ready:
            ordered.append(r)
            done.add(r.id)
        pending = [r for r in pending if r.id not in done]
    return ordered + pending, {r.id for r in pending}


def rule_matches(rule: Optional[dict], participation: Optional[EventParticipation],
                 platform_role_id: Optional[int],
                 any_event_statuses: frozenset[str] = frozenset(),
                 held_labels: frozenset[int] = frozenset()) -> bool:
    """any_event_statuses: the statuses the user has for any event.
    held_labels: the labels the user holds (final) among those the rule refers to."""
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
    excluded = rule.get("exclude_label_ids")
    if excluded and held_labels.intersection(excluded):
        return False
    required = rule.get("require_label_ids")
    if required and not held_labels.intersection(required):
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
    the given DiscordRole ids, and only users linked to Discord).

    With role_ids, the labels the requested ones depend on are computed too,
    then left out of the result."""
    event = await active_event(db)
    roles = list((await db.execute(
        select(DiscordRole).where(DiscordRole.is_active == True).order_by(DiscordRole.name)  # noqa: E712
    )).scalars().all())
    if role_ids is not None:
        wanted = set(role_ids)
        by_id = {r.id: r for r in roles}
        needed: set[int] = set()
        frontier = [i for i in wanted if i in by_id]
        while frontier:
            pk = frontier.pop()
            if pk not in needed:
                needed.add(pk)
                frontier.extend(i for i in label_refs(by_id[pk].rule) if i in by_id)
        roles = [r for r in roles if r.id in needed]
    result = await _compute(db, event, roles, linked_only)
    if role_ids is not None:
        result.roles = [r for r in result.roles if r.id in wanted]
        trimmed = {uid: {pk: m for pk, m in held.items() if pk in wanted} for uid, held in result.held.items()}
        result.held = {uid: held for uid, held in trimmed.items() if held}
    return result


async def _compute(db: AsyncSession, event: Optional[Event], roles: list[DiscordRole],
                   linked_only: bool) -> Memberships:
    result = Memberships(event=event, roles=roles, users={})
    if not roles:
        return result

    uq = select(User).where(User.is_active == True)  # noqa: E712
    if linked_only:
        uq = uq.where(User.snowflake_id.is_not(None))
    ordered, cyclic = dependency_order(roles)
    if cyclic:
        logger.error("Discord label rules form a cycle (ids %s); their rule matches are ignored, "
                     "hand assignments still count", sorted(cyclic))
    # Rule-evaluation order: a label's dependencies are final before it's evaluated.
    ruled = [r for r in ordered if r.rule and r.id not in cyclic]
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
                # Hand assignments were loaded first and dependencies were
                # evaluated earlier, so these are the final memberships.
                labels = frozenset(result.held.get(user.id, ())) if label_refs(role.rule) else frozenset()
                if rule_matches(role.rule, part, platform_role_id, held, labels):
                    result.held.setdefault(user.id, {}).setdefault(role.id, Membership()).by_rule = True
    return result
