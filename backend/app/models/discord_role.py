"""Discord roles the platform manages (#52).

A DiscordRole is a role in the Discord server whose membership the platform
owns. It is separate from platform permission roles (Role): a user can hold
any number of Discord roles, filled by the role's rule and/or by hand.

scope:
  event       manual assignments belong to an event; only the active event's count
  persistent  manual assignments last until removed (event_id is NULL)

rule (JSON, optional): set fields must all match; values in a field are alternatives.
  {"event_statuses": ["confirmed"], "verified": true, "platform_role_ids": [3]}
event_statuses and verified refer to the active event. any_event_statuses
matches a participation in any event, past (archived included) or current,
so a role based on it lasts between events (#170). An empty rule means
manual assignment only.
"""
from sqlalchemy import (
    Boolean, Column, ForeignKey, Index, Integer, JSON, String, TIMESTAMP, UniqueConstraint, func, text,
)
from sqlalchemy.orm import relationship

from app.database import Base


class DiscordRoleScope:
    EVENT = "event"
    PERSISTENT = "persistent"
    ALL = (EVENT, PERSISTENT)


class DiscordRole(Base):
    __tablename__ = "discord_roles"
    __table_args__ = (UniqueConstraint("discord_role_id", name="uq_discord_roles_discord_role_id"),)

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    discord_role_id = Column(String(32), nullable=False)
    description = Column(String(500), nullable=True)
    color = Column(String(7), nullable=True)  # "#rrggbb", for the label chip
    scope = Column(String(20), nullable=False, default=DiscordRoleScope.EVENT)
    rule = Column(JSON, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now())
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now())

    assignments = relationship(
        "DiscordRoleAssignment", back_populates="discord_role",
        cascade="all, delete-orphan", passive_deletes=True,
    )


class DiscordRoleAssignment(Base):
    """A hand assignment of a Discord role to a user (per event for event-scoped roles)."""
    __tablename__ = "discord_role_assignments"
    __table_args__ = (
        UniqueConstraint("discord_role_id", "user_id", "event_id", name="uq_discord_role_assignment"),
        # NULLs are distinct in a unique constraint, so persistent assignments
        # (event_id NULL) need their own partial index.
        Index("uq_discord_role_assignment_persistent", "discord_role_id", "user_id", unique=True,
              postgresql_where=text("event_id IS NULL"), sqlite_where=text("event_id IS NULL")),
    )

    id = Column(Integer, primary_key=True, index=True)
    discord_role_id = Column(
        Integer, ForeignKey("discord_roles.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    event_id = Column(Integer, ForeignKey("events.id", ondelete="CASCADE"), nullable=True, index=True)
    assigned_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now())

    discord_role = relationship("DiscordRole", back_populates="assignments")
