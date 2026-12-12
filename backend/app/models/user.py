"""User/Invitee model."""
from sqlalchemy import Column, Integer, String, Boolean, BigInteger, Date, TIMESTAMP, Index, ForeignKey, JSON
from sqlalchemy.sql import func, false as sa_false
from sqlalchemy.orm import relationship
from sqlalchemy.ext.hybrid import hybrid_property
import enum
from typing import TYPE_CHECKING, Optional
from app.database import Base

if TYPE_CHECKING:  # annotations only; avoids a runtime import cycle
    from app.models.event import EventParticipation


class UserRole(str, enum.Enum):
    """User role enumeration."""
    ADMIN = "admin"  # Full access - event management, bulk emails, all invitees
    SPONSOR = "sponsor"  # Can manage invitees they sponsor
    INVITEE = "invitee"  # Invited to participate - becomes participant when confirmed


class User(Base):
    """
    User/Invitee model - replaces CyberX Master Invite SharePoint list.

    Users start as 'invitees' (role=INVITEE) and become 'participants'
    when they confirm participation for a specific event year.
    """

    __tablename__ = "users"

    # Primary Key
    id = Column(Integer, primary_key=True, index=True)

    # Basic Information
    email = Column(String(255), nullable=False, index=True)  # Original email for sending
    email_normalized = Column(String(255), unique=True, nullable=False, index=True)  # Normalized for lookups
    first_name = Column(String(255), nullable=False)
    last_name = Column(String(255), nullable=False)
    country = Column(String(100), nullable=False)

    # Role and Permissions
    role = Column(
        String(20),
        default=UserRole.INVITEE.value,
        nullable=False,
        index=True
    )

    # Dynamic role (FK to roles table)
    role_id = Column(
        Integer,
        ForeignKey('roles.id', ondelete='SET NULL'),
        nullable=True,
        index=True
    )

    # Per-user permission overrides: {"add": [...], "remove": [...]}
    permission_overrides = Column(JSON, default=dict, nullable=False)

    # Sponsor relationship - who sponsored this invitee
    sponsor_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    sponsor = relationship("User", remote_side=[id], backref="sponsored_invitees", foreign_keys=[sponsor_id])

    # Legacy sponsor field (for migration from CSV)
    sponsor_email = Column(String(255), nullable=True)

    # Account Status
    # DEPRECATED: Use EventParticipation.status for event-specific tracking
    # This field will be removed once migration is complete
    confirmed = Column(String(20), default='UNKNOWN', nullable=False)  # YES/NO/UNKNOWN
    confirmed_at = Column(TIMESTAMP(timezone=True), nullable=True)  # When user confirmed participation
    decline_reason = Column(String(500), nullable=True)  # Optional reason for declining participation
    email_status = Column(String(50), default='GOOD', nullable=False)  # GOOD/BOUNCED/SPAM_REPORTED/UNSUBSCRIBED
    email_status_timestamp = Column(BigInteger, nullable=True)

    # Confirmation & Terms
    confirmation_code = Column(String(100), unique=True, nullable=True, index=True)
    confirmation_sent_at = Column(TIMESTAMP(timezone=True), nullable=True)
    terms_accepted = Column(Boolean, default=False, nullable=False)
    terms_accepted_at = Column(TIMESTAMP(timezone=True), nullable=True)
    terms_version = Column(String(50), nullable=True)

    # Credentials
    pandas_username = Column(String(255), unique=True, nullable=True, index=True)
    _pandas_password_encrypted = Column('pandas_password', String(500), nullable=True)  # Encrypted storage (Fernet)
    _password_phonetic_encrypted = Column('password_phonetic', String(500), nullable=True)  # Encrypted storage (Fernet)
    password_hash = Column(String(255), nullable=True)  # For web portal login (bcrypt)

    # Keycloak Sync Status
    keycloak_synced = Column(Boolean, default=False, nullable=False)

    # Password Reset
    password_reset_token = Column(String(100), unique=True, nullable=True, index=True)
    password_reset_expires = Column(TIMESTAMP(timezone=True), nullable=True)

    # Discord Integration
    discord_username = Column(String(255), nullable=True)
    snowflake_id = Column(String(100), nullable=True)
    # Set when the bot reports a linked user left the server (#175): left,
    # kicked, pruned or banned. Cleared when they rejoin or re-verify.
    discord_left_at = Column(TIMESTAMP(timezone=True), nullable=True)
    discord_left_reason = Column(String(20), nullable=True)

    # Communication Tracking
    invite_sent = Column(TIMESTAMP(timezone=True), nullable=True)
    invite_reminder_sent = Column(TIMESTAMP(timezone=True), nullable=True)
    last_invite_sent = Column(TIMESTAMP(timezone=True), nullable=True)

    # Multi-stage Invitation Reminders
    reminder_1_sent_at = Column(TIMESTAMP(timezone=True), nullable=True)
    reminder_2_sent_at = Column(TIMESTAMP(timezone=True), nullable=True)
    reminder_3_sent_at = Column(TIMESTAMP(timezone=True), nullable=True)
    password_email_sent = Column(TIMESTAMP(timezone=True), nullable=True)
    survey_email_sent = Column(TIMESTAMP(timezone=True), nullable=True)

    # In-Person Attendance
    confirmed_in_person = Column(Boolean, default=False)

    # Privacy choices and retention
    # future_contact_consent: None = never asked (record predates consent collection),
    # True = asked to be invited to future events / receive announcements, False = chose not to.
    future_contact_consent = Column(Boolean, nullable=True)
    future_contact_consent_at = Column(TIMESTAMP(timezone=True), nullable=True)
    # Post-event surveys rely on legitimate interest; anyone can object (opt out)
    # from their profile or the link in every survey email.
    survey_opt_out = Column(Boolean, nullable=False, default=False, server_default=sa_false())
    survey_opt_out_at = Column(TIMESTAMP(timezone=True), nullable=True)
    age_attestation = Column(String(50), nullable=True)  # Version/kind of the age statement accepted
    age_attested_at = Column(TIMESTAMP(timezone=True), nullable=True)
    last_login_at = Column(TIMESTAMP(timezone=True), nullable=True)  # Portal sign-in (inactivity rule)
    retention_hold_until = Column(TIMESTAMP(timezone=True), nullable=True)  # Admin "keep" flag
    deletion_warning_sent_at = Column(TIMESTAMP(timezone=True), nullable=True)  # Inactive-account notice

    # Participants under 18. birth_year_month (1st of the month, no day) is only
    # collected when someone says they're under 18, is used to compute adult_on,
    # and is cleared once they turn 18.
    birth_year_month = Column(Date, nullable=True)
    adult_on = Column(Date, nullable=True)  # First day of the month they turn 18
    # Guardian link: a relationship between two accounts, never a role or permission.
    guardian_user_id = Column(Integer, ForeignKey('users.id', ondelete='SET NULL'), nullable=True, index=True)
    guardian_link_status = Column(String(20), nullable=True)  # pending / confirmed / rejected
    # Guardian email typed by the minor when it matched no confirmed participant;
    # kept only until it matches or for 30 days.
    guardian_email_pending = Column(String(255), nullable=True)
    guardian_email_pending_at = Column(TIMESTAMP(timezone=True), nullable=True)

    # System Fields
    is_admin = Column(Boolean, default=False)  # Legacy - use role instead
    is_active = Column(Boolean, default=True)

    # User Preferences
    theme_preference = Column(String(10), default='light', nullable=False)  # 'light' or 'dark'

    # Timestamps
    created_at = Column(TIMESTAMP(timezone=True), server_default=func.now())
    updated_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now())

    # Event participation relationship
    event_participations = relationship(
        "EventParticipation",
        back_populates="user",
        foreign_keys="EventParticipation.user_id",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    # Dynamic role relationship
    role_obj = relationship(
        "Role",
        back_populates="users",
        foreign_keys=[role_id]
    )

    # Guardian (parent/legal guardian) of a participant under 18
    guardian = relationship(
        "User", remote_side=[id], foreign_keys=[guardian_user_id], backref="guarded_minors"
    )

    # Indexes
    __table_args__ = (
        Index('idx_users_email', 'email'),
        Index('idx_users_pandas_username', 'pandas_username'),
        Index('idx_users_confirmed', 'confirmed'),
        Index('idx_users_email_status', 'email_status'),
        Index('idx_users_role', 'role'),
        Index('idx_users_sponsor_id', 'sponsor_id'),
        Index('idx_users_role_id', 'role_id'),
    )

    # Helper properties for role checking
    @property
    def is_admin_role(self) -> bool:
        """Check if user has admin role."""
        return self.role == UserRole.ADMIN.value or self.is_admin

    @property
    def is_sponsor_role(self) -> bool:
        """Check if user has sponsor role (or higher)."""
        return self.role in (UserRole.ADMIN.value, UserRole.SPONSOR.value) or self.is_admin

    @property
    def is_invitee_role(self) -> bool:
        """Check if user has invitee role (regular user, not admin/sponsor)."""
        return self.role == UserRole.INVITEE.value and not self.is_admin

    @property
    def can_manage_invitees(self) -> bool:
        """Check if user can manage invitees."""
        return self.is_sponsor_role

    @property
    def can_send_bulk_emails(self) -> bool:
        """Check if user can send bulk emails to all invitees."""
        return self.is_admin_role

    @property
    def is_minor(self) -> bool:
        """Under 18 today (computed from adult_on; nothing stored)."""
        from datetime import date
        return self.adult_on is not None and self.adult_on > date.today()

    @property
    def full_name(self) -> str:
        """Get user's full name."""
        return f"{self.first_name} {self.last_name}"

    # Permission resolution methods
    def get_effective_permissions(self) -> set:
        """
        Calculate effective permissions for this user.

        Resolution: (role.permissions + overrides.add) - overrides.remove
        Falls back to legacy role string if role_obj is not set.
        """
        from app.utils.permissions import get_permissions_for_role_string

        # New system: use role relationship
        if self.role_obj:
            base_perms = set(self.role_obj.permissions or [])
            overrides = self.permission_overrides or {}
            add_perms = set(overrides.get("add", []))
            remove_perms = set(overrides.get("remove", []))
            return (base_perms | add_perms) - remove_perms

        # Legacy fallback: derive from role string
        if self.role:
            return get_permissions_for_role_string(self.role)

        return set()

    def has_permission(self, *perms: str) -> bool:
        """Check if user has ALL specified permissions."""
        effective = self.get_effective_permissions()
        return all(p in effective for p in perms)

    def has_any_permission(self, *perms: str) -> bool:
        """Check if user has ANY of the specified permissions."""
        effective = self.get_effective_permissions()
        return any(p in effective for p in perms)

    # Participation tracking properties.
    # These read self.event_participations, so under async SQLAlchemy the
    # relationship must already be loaded (selectinload) or access raises
    # MissingGreenlet. Callers holding participation rows without that load
    # (e.g. the session-loaded current user) should call
    # participation_summary() on the rows directly.
    @property
    def years_invited(self) -> int:
        """Count how many years this user has been invited."""
        return participation_summary(self.event_participations)["years_invited"]

    @property
    def years_participated(self) -> int:
        """Count how many years this user has confirmed participation."""
        return participation_summary(self.event_participations)["years_participated"]

    @property
    def participation_rate(self) -> float:
        """Calculate participation rate as a percentage."""
        return participation_summary(self.event_participations)["participation_rate"]

    @property
    def is_chronic_non_participant(self) -> bool:
        """
        Check if this user is a chronic non-participant.

        Criteria: Invited 3+ years and never participated.
        """
        return participation_summary(self.event_participations)["is_chronic_non_participant"]

    @property
    def should_recommend_removal(self) -> bool:
        """
        Recommend removal from invitee list based on participation history.

        Criteria:
        - Invited 3+ years with 0 participations, OR
        - Invited 5+ years with participation rate < 20%
        """
        return participation_summary(self.event_participations)["should_recommend_removal"]

    # Event-specific confirmation helpers
    async def get_participation_for_event(self, event_id: int, session) -> Optional["EventParticipation"]:
        """
        Get EventParticipation record for a specific event.

        Args:
            event_id: The event ID to check
            session: Database session (AsyncSession)

        Returns:
            EventParticipation or None if not found
        """
        from sqlalchemy import select
        from app.models.event import EventParticipation

        result = await session.execute(
            select(EventParticipation).where(
                EventParticipation.user_id == self.id,
                EventParticipation.event_id == event_id
            )
        )
        return result.scalar_one_or_none()

    async def is_confirmed_for_event(self, event_id: int, session) -> bool:
        """
        Check if user is confirmed for a specific event.

        Args:
            event_id: The event ID to check
            session: Database session (AsyncSession)

        Returns:
            True if user has confirmed participation for this event
        """
        from app.models.event import ParticipationStatus

        participation = await self.get_participation_for_event(event_id, session)
        return participation and participation.status == ParticipationStatus.CONFIRMED.value

    async def get_current_event_participation(self, session) -> Optional["EventParticipation"]:
        """
        Get EventParticipation record for the current active event.

        Args:
            session: Database session (AsyncSession)

        Returns:
            EventParticipation for current event or None
        """
        from app.services.event_service import EventService

        event_service = EventService(session)
        event = await event_service.get_current_event()

        if not event:
            return None

        return await self.get_participation_for_event(event.id, session)

    def can_manage_invitee(self, invitee: "User") -> bool:
        """Check if this user can manage a specific invitee."""
        # Admins can manage anyone
        if self.is_admin_role:
            return True
        # Sponsors can manage invitees they sponsor
        if self.is_sponsor_role and invitee.sponsor_id == self.id:
            return True
        return False

    # Encrypted pandas_password property
    @hybrid_property
    def pandas_password(self) -> Optional[str]:
        """
        Get decrypted pandas password.

        Returns:
            Decrypted password or None
        """
        # Defensive check: if accessed at class level (not instance), return None
        # This prevents errors during SQLAlchemy inspection or class-level access
        from sqlalchemy.orm.attributes import InstrumentedAttribute
        if isinstance(self._pandas_password_encrypted, InstrumentedAttribute):
            return None

        if self._pandas_password_encrypted is None:
            return None

        try:
            from app.utils.encryption import decrypt_field
            return decrypt_field(self._pandas_password_encrypted)
        except Exception as e:
            # If decryption fails, assume it's plaintext (for backward compatibility during migration)
            import logging
            logger = logging.getLogger(__name__)
            logger.warning(f"Failed to decrypt pandas_password for user {self.id}: {e}")
            # Return the raw value (likely plaintext from before encryption)
            return self._pandas_password_encrypted

    @pandas_password.setter
    def pandas_password(self, value: Optional[str]) -> None:
        """
        Set pandas password (automatically encrypts).

        Args:
            value: Plaintext password to encrypt and store
        """
        if value is None:
            self._pandas_password_encrypted = None
            return

        try:
            from app.utils.encryption import encrypt_field
            self._pandas_password_encrypted = encrypt_field(value)
        except Exception as e:
            # If encryption fails (e.g., encryptor not initialized during migration),
            # store as plaintext temporarily
            import logging
            logger = logging.getLogger(__name__)
            logger.warning(f"Failed to encrypt pandas_password for user {self.id}: {e}")
            self._pandas_password_encrypted = value

    # Encrypted password_phonetic property
    @hybrid_property
    def password_phonetic(self) -> Optional[str]:
        """Get decrypted password phonetic."""
        from sqlalchemy.orm.attributes import InstrumentedAttribute
        if isinstance(self._password_phonetic_encrypted, InstrumentedAttribute):
            return None

        if self._password_phonetic_encrypted is None:
            return None

        try:
            from app.utils.encryption import decrypt_field
            return decrypt_field(self._password_phonetic_encrypted)
        except Exception as e:
            # If decryption fails, assume it's plaintext (backward compatibility)
            import logging
            logger = logging.getLogger(__name__)
            logger.warning(f"Failed to decrypt password_phonetic for user {self.id}: {e}")
            return self._password_phonetic_encrypted

    @password_phonetic.setter
    def password_phonetic(self, value: Optional[str]) -> None:
        """Set password phonetic (automatically encrypts)."""
        if value is None:
            self._password_phonetic_encrypted = None
            return

        try:
            from app.utils.encryption import encrypt_field
            self._password_phonetic_encrypted = encrypt_field(value)
        except Exception as e:
            import logging
            logger = logging.getLogger(__name__)
            logger.warning(f"Failed to encrypt password_phonetic for user {self.id}: {e}")
            self._password_phonetic_encrypted = value

    def __repr__(self):
        return f"<User(id={self.id}, email={self.email}, role={self.role}, name={self.full_name})>"


# Event listener to automatically set email_normalized from email
from sqlalchemy import event


@event.listens_for(User, 'before_insert')
@event.listens_for(User, 'before_update')
def normalize_user_email(mapper, connection, target):
    """
    Automatically normalize email when User is created or updated.

    This ensures email_normalized is always set correctly, even when
    tests or code create User objects without explicitly setting it.
    """
    if target.email and not target.email_normalized:
        from app.api.utils.validation import normalize_email
        target.email_normalized = normalize_email(target.email)


def participation_summary(participations) -> dict:
    """Participation totals and removal flags for a list of EventParticipation rows."""
    from app.models.event import ParticipationStatus

    participations = participations or []
    invited = len(participations)
    participated = sum(1 for p in participations if p.status == ParticipationStatus.CONFIRMED.value)
    rate = (participated / invited) * 100 if invited else 0.0
    chronic = invited >= 3 and participated == 0
    return {
        "years_invited": invited,
        "years_participated": participated,
        "participation_rate": rate,
        "is_chronic_non_participant": chronic,
        "should_recommend_removal": chronic or (invited >= 5 and rate < 20),
    }
