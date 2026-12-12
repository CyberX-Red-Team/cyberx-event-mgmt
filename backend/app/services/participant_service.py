"""Participant service for managing participants."""
import secrets
import string
import logging
from datetime import datetime, timezone
from typing import Optional, List, Tuple
from sqlalchemy import select, func, or_, delete, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.user import User, UserRole
from app.models.role import Role
from app.models.vpn import VPNCredential
from app.models.session import Session
from app.services.session_revocation import revoke_user_sessions
from app.services.keycloak_sync_service import queue_keycloak_password_sync, queue_keycloak_state_sync
from app.models.event import EventParticipation
from app.utils.security import hash_password
from app.services.email_queue_service import EmailQueueService
from fastapi import HTTPException
from app.api.utils.validation import normalize_email
from app.config import get_settings

logger = logging.getLogger(__name__)


class ParticipantService:
    """Service for managing event participants."""

    # Email statuses that should NOT receive emails
    BLOCKED_EMAIL_STATUSES = {'BOUNCED', 'SPAM_REPORTED', 'UNSUBSCRIBED'}

    def __init__(self, session: AsyncSession):
        """Initialize participant service."""
        self.session = session

    def _can_send_email(self, email_status: str) -> bool:
        """
        Check if emails can be sent to this email status.

        Allows: GOOD, UNKNOWN (needs verification)
        Blocks: BOUNCED, SPAM_REPORTED, UNSUBSCRIBED
        """
        return email_status not in self.BLOCKED_EMAIL_STATUSES

    async def get_participant(self, participant_id: int) -> Optional[User]:
        """Get a participant by ID with sponsor and participation relationships loaded."""
        result = await self.session.execute(
            select(User)
            .options(
                selectinload(User.sponsor),
                selectinload(User.event_participations),
                selectinload(User.guarded_minors),
            )
            .where(User.id == participant_id)
        )
        return result.scalar_one_or_none()

    async def get_sponsor(self, sponsor_id: int) -> Optional[User]:
        """Get a sponsor by ID (must be admin or sponsor role)."""
        result = await self.session.execute(
            select(User).where(
                User.id == sponsor_id,
                User.role.in_([UserRole.ADMIN.value, UserRole.SPONSOR.value])
            )
        )
        return result.scalar_one_or_none()

    async def get_participant_by_email(self, email: str) -> Optional[User]:
        """Get a participant by email (case-insensitive, Gmail alias aware)."""
        normalized_email = normalize_email(email)
        result = await self.session.execute(
            select(User).where(User.email_normalized == normalized_email)
        )
        return result.scalar_one_or_none()

    _GROUPABLE_PARTICIPANT_COLUMNS = {"sponsor_id", "confirmed", "role_id", "country"}

    async def list_participants(
        self,
        page: int = 1,
        page_size: int = 50,
        search: Optional[str] = None,
        confirmed: Optional[str] = None,
        has_vpn: Optional[bool] = None,
        is_active: Optional[bool] = None,
        email_status: Optional[str] = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        sponsor_id: Optional[int] = None,
        role: Optional[str] = None,
        role_id: Optional[int] = None,
        country: Optional[str] = None,
        event_id: Optional[int] = None,
        group_by: Optional[str] = None,
    ) -> Tuple[List[User], int]:
        """
        List participants with filtering and pagination.

        Args:
            sponsor_id: If provided, only return participants sponsored by this user
            role: If provided, filter by base role type (admin, sponsor, invitee)
            role_id: If provided, filter by specific role ID
            event_id: If provided with confirmed filter, uses event-specific EventParticipation status

        Returns:
            Tuple of (list of users, total count)
        """
        # Build base query with sponsor and participation relationships loaded
        query = select(User).options(
            selectinload(User.sponsor),
            selectinload(User.event_participations)
        )
        count_query = select(func.count(User.id))

        # Filter by sponsor if provided (for sponsor role users)
        if sponsor_id is not None:
            query = query.where(User.sponsor_id == sponsor_id)
            count_query = count_query.where(User.sponsor_id == sponsor_id)

        # Filter by role: role_id takes precedence over base type
        if role_id:
            query = query.where(User.role_id == role_id)
            count_query = count_query.where(User.role_id == role_id)
        elif role:
            query = query.where(User.role == role)
            count_query = count_query.where(User.role == role)

        # Apply filters
        if search:
            search_filter = or_(
                User.email.ilike(f"%{search}%"),
                User.first_name.ilike(f"%{search}%"),
                User.last_name.ilike(f"%{search}%"),
                User.pandas_username.ilike(f"%{search}%"),
                User.discord_username.ilike(f"%{search}%")
            )
            query = query.where(search_filter)
            count_query = count_query.where(search_filter)

        if confirmed:
            if event_id:
                # Event-specific filtering via EventParticipation
                from app.models.event import ParticipationStatus
                from sqlalchemy import and_

                # Map legacy confirmed values to EventParticipation status values
                status_map = {
                    'YES': [ParticipationStatus.CONFIRMED.value],
                    'NO': [ParticipationStatus.DECLINED.value],
                    'UNKNOWN': [ParticipationStatus.INVITED.value, ParticipationStatus.NO_RESPONSE.value]
                }

                if confirmed in status_map:
                    status_values = status_map[confirmed]
                    query = query.join(EventParticipation, and_(
                        EventParticipation.user_id == User.id,
                        EventParticipation.event_id == event_id
                    )).where(EventParticipation.status.in_(status_values))
                    count_query = count_query.join(EventParticipation, and_(
                        EventParticipation.user_id == User.id,
                        EventParticipation.event_id == event_id
                    )).where(EventParticipation.status.in_(status_values))
            else:
                # Legacy global filtering (backward compatible)
                query = query.where(User.confirmed == confirmed)
                count_query = count_query.where(User.confirmed == confirmed)

        if is_active is not None:
            query = query.where(User.is_active == is_active)
            count_query = count_query.where(User.is_active == is_active)

        if email_status:
            query = query.where(User.email_status == email_status)
            count_query = count_query.where(User.email_status == email_status)

        if country:
            query = query.where(User.country == country)
            count_query = count_query.where(User.country == country)

        # Get total count
        total_result = await self.session.execute(count_query)
        total = total_result.scalar()

        # Apply sorting (whitelist to prevent attribute enumeration)
        ALLOWED_SORT_COLUMNS = {
            "created_at", "email", "first_name", "last_name",
            "company", "country", "is_active",
        }
        sort_column = getattr(User, sort_by, User.created_at) if sort_by in ALLOWED_SORT_COLUMNS else User.created_at

        # When grouping, prepend group column as primary sort so same-group
        # rows are contiguous (prevents split groups in the frontend).
        if group_by and group_by in self._GROUPABLE_PARTICIPANT_COLUMNS:
            group_col = getattr(User, group_by)
            query = query.order_by(group_col.asc().nullslast())

        if sort_order == "desc":
            query = query.order_by(sort_column.desc())
        else:
            query = query.order_by(sort_column.asc())

        # Apply pagination (skip when grouping to return all rows for accurate groups)
        if not (group_by and group_by in self._GROUPABLE_PARTICIPANT_COLUMNS):
            offset = (page - 1) * page_size
            query = query.offset(offset).limit(page_size)

        # Execute query
        result = await self.session.execute(query)
        participants = result.scalars().all()

        # Filter by VPN status if needed (requires join)
        if has_vpn is not None:
            filtered = []
            for p in participants:
                vpn_result = await self.session.execute(
                    select(VPNCredential).where(VPNCredential.assigned_to_user_id == p.id)
                )
                vpn = vpn_result.scalar_one_or_none()
                if (has_vpn and vpn) or (not has_vpn and not vpn):
                    filtered.append(p)
            participants = filtered

        return list(participants), total

    async def create_participant(
        self,
        email: str,
        first_name: str,
        last_name: str,
        country: str = "USA",
        confirmed: str = "UNKNOWN",
        pandas_username: Optional[str] = None,
        pandas_password: Optional[str] = None,
        discord_username: Optional[str] = None,
        sponsor_email: Optional[str] = None,
        sponsor_id: Optional[int] = None,
        role: str = UserRole.INVITEE.value,
        role_id: Optional[int] = None,
        is_admin: bool = False
    ) -> User:
        """Create a new participant."""
        # Backstop for the route-level check: never re-create someone on the
        # do-not-invite list.
        from app.services.invite_suppression_service import (
            InviteSuppressionService, SUPPRESSED_MESSAGE,
        )
        if await InviteSuppressionService(self.session).is_suppressed(email):
            raise HTTPException(status_code=409, detail=SUPPRESSED_MESSAGE)

        # Store original email for sending, calculate normalized for lookups
        email_original = email.strip()  # Remove leading/trailing whitespace only
        email_normalized = normalize_email(email)

        # IMPORTANT: Only generate credentials if explicitly provided OR if user is already confirmed
        # For new invitees with UNKNOWN status, credentials are generated AFTER they accept terms (USER_CONFIRMED workflow)
        # Sponsors and admins always get immediate credentials
        should_generate_credentials = (
            confirmed == 'YES' or  # User is already confirmed
            pandas_username is not None or  # Credentials explicitly provided
            pandas_password is not None or  # Credentials explicitly provided
            role in [UserRole.ADMIN.value, UserRole.SPONSOR.value]  # Admin/sponsor get immediate credentials
        )

        if should_generate_credentials:
            # Generate pandas username if not provided
            if not pandas_username:
                pandas_username = await self._generate_username(first_name, last_name)

            # Generate password if not provided
            if not pandas_password:
                pandas_password = self._generate_password()
                logger.info(
                    f"Generated credentials during user creation for {email} (role: {role}, "
                    f"confirmed: {confirmed})"
                )
        else:
            # New invitees: credentials will be generated after confirmation
            logger.info(
                f"Deferring credential generation for {email} (role: {role}, confirmed: {confirmed}) "
                f"until after confirmation"
            )
            pandas_username = None
            pandas_password = None

        # If is_admin is True (legacy), set role to admin
        if is_admin and role == UserRole.INVITEE.value:
            role = UserRole.ADMIN.value

        # Import locally to avoid circular dependency
        from app.api.routes.public import generate_phonetic_password

        participant = User(
            email=email_original,
            email_normalized=email_normalized,
            first_name=first_name,
            last_name=last_name,
            country=country,
            confirmed=confirmed,
            email_status="UNKNOWN",
            pandas_username=pandas_username,
            pandas_password=pandas_password,
            password_hash=hash_password(pandas_password) if pandas_password else None,
            password_phonetic=generate_phonetic_password(pandas_password) if pandas_password else None,
            discord_username=discord_username,
            sponsor_email=sponsor_email,
            sponsor_id=sponsor_id,
            role=role,
            role_id=role_id,
            is_admin=is_admin or role == UserRole.ADMIN.value,
            is_active=True
        )

        self.session.add(participant)
        await self.session.commit()
        await self.session.refresh(participant)

        # Log final credential state after creation
        logger.info(
            f"Created user {participant.id} ({participant.email}, role: {participant.role}). "
            f"Credentials state: username={participant.pandas_username is not None}, "
            f"password={participant.pandas_password is not None}, "
            f"encrypted_password={participant._pandas_password_encrypted is not None}"
        )

        # Check if should send invitation based on role and event status
        is_event_participant = role in [UserRole.INVITEE.value, UserRole.SPONSOR.value]

        if is_event_participant:
            from app.services.event_service import EventService
            from app.services.workflow_service import WorkflowService

            event_service = EventService(self.session)
            event = await event_service.get_current_event()

            # Send invitations if event is active and:
            # - TEST MODE ALWAYS RESTRICTS: Only send to sponsors if test mode is enabled
            # - Otherwise: Send if registration is open
            should_send_invitation = False
            if event and event.is_active:
                if event.test_mode:
                    # Test mode: Only sponsors receive invitations
                    should_send_invitation = (role == UserRole.SPONSOR.value)
                else:
                    # Normal mode: Send if registration is open
                    should_send_invitation = event.registration_open

            if should_send_invitation:
                has_credentials = participant.pandas_username is not None and participant.pandas_password is not None

                if confirmed == 'YES' and has_credentials:
                    # Already confirmed (legacy import or manual creation with confirmed=YES)
                    # Send credentials immediately — no need to wait for confirmation
                    try:
                        workflow_service = WorkflowService(self.session)
                        await workflow_service.trigger_workflow(
                            trigger_event="user_created",
                            user_id=participant.id,
                            custom_vars={
                                "event_name": event.name,
                                "event_year": str(event.year),
                                "role": role,
                                "pandas_username": participant.pandas_username,
                                "pandas_password": participant.pandas_password,
                                "password_phonetic": participant.password_phonetic,
                                "login_url": f"{get_settings().FRONTEND_URL}/login"
                            }
                        )
                        logger.info(f"Triggered user_created workflow for pre-confirmed {role} {participant.id}")
                    except Exception as e:
                        logger.error(f"Failed to trigger workflow for {role} {participant.id}: {str(e)}")
                elif has_credentials:
                    # Not yet confirmed — defer credentials until confirmation.
                    # Generate confirmation code so invitation email can be sent.
                    participant.confirmation_code = secrets.token_urlsafe(32)
                    participant.confirmation_sent_at = datetime.now(timezone.utc)
                    await self.session.commit()
                    logger.info(
                        f"{role} {participant.id} created with credentials — "
                        f"waiting for confirmation before sending password email "
                        f"(will trigger via user_confirmed workflow)"
                    )
                else:
                    # No credentials yet (invitees) — handled by invitation task
                    participant.confirmation_code = secrets.token_urlsafe(32)
                    participant.confirmation_sent_at = datetime.now(timezone.utc)
                    await self.session.commit()
                    logger.info(f"Skipped credentials for {role} {participant.id} (no credentials yet - will be handled by invitation task)")
            else:
                # Log why invitation was not sent
                from app.services.audit_service import AuditService
                audit_service = AuditService(self.session)

                if event and event.is_active and event.test_mode and role != UserRole.SPONSOR.value:
                    # Blocked by test mode
                    reason = "test_mode_restricted_non_sponsor"
                    await audit_service.log_invitation_blocked(
                        user_id=participant.id,  # Self-action (user created themselves or admin created them)
                        target_user_id=participant.id,
                        reason=reason,
                        event_id=event.id if event else None
                    )
                    logger.info(f"{role} created but invitation BLOCKED by test mode (non-sponsor)")
                else:
                    # Blocked by registration closed or event inactive
                    logger.info(f"{role} created but invitation NOT sent (event inactive or registration closed)")

                # If already confirmed, send credentials even though invitation was blocked
                # For invitees: Only send if event is active (no passwords before campaign starts)
                # For sponsors/admins: Always send (they need portal access)
                if confirmed == 'YES' and self._can_send_email(participant.email_status):
                    should_send_now = (role != UserRole.INVITEE.value) or (event and event.is_active)
                    has_credentials = participant.pandas_username is not None and participant.pandas_password is not None

                    if should_send_now and has_credentials:
                        try:
                            queue_service = EmailQueueService(self.session)
                            await queue_service.enqueue_email(
                                user_id=participant.id,
                                template_name="password",
                                priority=3,
                                custom_vars={
                                    "first_name": participant.first_name,
                                    "last_name": participant.last_name,
                                    "email": participant.email,
                                    "pandas_username": participant.pandas_username,
                                    "pandas_password": participant.pandas_password,
                                    "password_phonetic": participant.password_phonetic,
                                    "login_url": f"{get_settings().FRONTEND_URL}/login"
                                }
                            )
                            logger.info(f"Queued password email for pre-confirmed {role} {participant.id}")
                        except Exception as e:
                            logger.error(f"Failed to queue email for {role} {participant.id}: {str(e)}")
                    elif not should_send_now:
                        logger.info(
                            f"Skipping password email for confirmed invitee {participant.id} "
                            f"- no active event (passwords sent when event activates)"
                        )
                else:
                    # Not confirmed — credentials deferred until confirmation
                    logger.info(
                        f"{role} {participant.id} created but invitation blocked — "
                        f"credentials will be sent after confirmation"
                    )

        # If user is already confirmed (legacy import or manual creation), queue password email
        # For invitees: Only send if there's an active event (no passwords before campaign starts)
        # For sponsors/admins: Always send (they need portal access regardless of event status)
        elif confirmed == 'YES' and self._can_send_email(participant.email_status):
            should_send_password = False

            if role == UserRole.INVITEE.value:
                # Invitees: Only send password if event is active
                from app.services.event_service import EventService
                event_service = EventService(self.session)
                event = await event_service.get_current_event()
                should_send_password = event and event.is_active

                if not should_send_password:
                    logger.info(
                        f"Skipping password email for invitee {participant.id} ({participant.email}) "
                        f"- no active event (passwords sent when event activates)"
                    )
            else:
                # Sponsors/admins: Always send password (need portal access)
                should_send_password = True

            if should_send_password:
                try:
                    queue_service = EmailQueueService(self.session)
                    await queue_service.enqueue_email(
                        user_id=participant.id,
                        template_name="password",
                        priority=3,
                        custom_vars={
                            "first_name": participant.first_name,
                            "last_name": participant.last_name,
                            "email": participant.email,
                            "pandas_username": participant.pandas_username,
                            "pandas_password": participant.pandas_password,
                            "password_phonetic": participant.password_phonetic,
                            "login_url": f"{get_settings().FRONTEND_URL}/login"
                        }
                    )
                    logger.info(
                        f"Queued password email for confirmed {role} {participant.id} ({participant.email})"
                    )
                except Exception as e:
                    logger.error(f"Failed to queue email for user {participant.id}: {str(e)}")

        return participant

    async def update_participant(
        self,
        participant_id: int,
        **kwargs
    ) -> Optional[User]:
        """Update a participant."""
        participant = await self.get_participant(participant_id)
        if not participant:
            return None

        # Track if confirmation status changed to YES
        old_confirmed = participant.confirmed
        was_confirmed = old_confirmed == 'YES'
        was_active = participant.is_active

        # is_active is nullable, but "no value" means "leave it" (the admin edit
        # form sends is_active on every save).
        if 'is_active' in kwargs and kwargs['is_active'] is None:
            kwargs = {k: v for k, v in kwargs.items() if k != 'is_active'}

        # SECURITY: Remove pandas_username from updates if somehow present
        # Usernames are auto-generated and should never be manually editable
        if 'pandas_username' in kwargs:
            logger.warning(f"Attempted to manually update pandas_username for user {participant_id} - ignoring")
            kwargs = {k: v for k, v in kwargs.items() if k != 'pandas_username'}

        # Special handling for password updates
        # IMPORTANT: When pandas_password is updated, also update password_hash
        if 'pandas_password' in kwargs and kwargs['pandas_password'] is not None:
            new_password = kwargs['pandas_password']
            participant.pandas_password = new_password
            participant.password_hash = hash_password(new_password)
            # Generate phonetic password for the new password
            from app.api.routes.public import generate_phonetic_password
            participant.password_phonetic = generate_phonetic_password(new_password)
            await revoke_user_sessions(self.session, [participant.id])
            # Keep the Keycloak password in step (same commit as the change below)
            await queue_keycloak_password_sync(self.session, participant, new_password)
            # Remove from kwargs so we don't set it again in the loop below
            kwargs = {k: v for k, v in kwargs.items() if k != 'pandas_password'}

        # Check for duplicate email if email is being changed
        if 'email' in kwargs and kwargs['email'] is not None:
            new_email = kwargs['email']
            new_normalized = normalize_email(new_email)
            if new_normalized != participant.email_normalized:
                existing = await self.session.execute(
                    select(User).where(
                        User.email_normalized == new_normalized,
                        User.id != participant_id
                    )
                )
                if existing.scalar_one_or_none():
                    raise HTTPException(
                        status_code=409,
                        detail=f"A user with email {new_email} already exists"
                    )
                kwargs['email_normalized'] = new_normalized
                # Reset email verification status — old status doesn't apply to new address
                kwargs['email_status'] = 'UNKNOWN'
                kwargs['email_status_timestamp'] = None

        # Update remaining fields (allow None values for nullable fields like sponsor_id)
        for key, value in kwargs.items():
            if hasattr(participant, key):
                setattr(participant, key, value)

        # Set confirmed_at timestamp when user confirms participation
        newly_confirmed = participant.confirmed == 'YES' and not was_confirmed
        if newly_confirmed:
            participant.confirmed_at = datetime.now(timezone.utc)

        participant.updated_at = datetime.now(timezone.utc)
        if participant.is_active != was_active:
            await self._apply_active_change(participant)
        await self.session.commit()
        await self.session.refresh(participant)

        # EVENT: Trigger workflows for user confirmation
        newly_confirmed = participant.confirmed == 'YES' and not was_confirmed
        if newly_confirmed and self._can_send_email(participant.email_status):
            try:
                from app.services.workflow_service import WorkflowService
                from app.models.email_workflow import WorkflowTriggerEvent

                workflow_service = WorkflowService(self.session)
                queued_count = await workflow_service.trigger_workflow(
                    trigger_event=WorkflowTriggerEvent.USER_CONFIRMED,
                    user_id=participant.id,
                    custom_vars={
                        "login_url": f"{get_settings().FRONTEND_URL}/login",
                        "event_name": "CyberX Red Team Exercise"
                    }
                )
                if queued_count > 0:
                    logger.info(
                        f"Triggered {queued_count} workflow(s) for newly confirmed user {participant.id} ({participant.email})"
                    )
            except Exception as e:
                logger.error(f"Failed to trigger workflows for user {participant.id}: {str(e)}")

        return participant

    async def delete_participant(self, participant_id: int) -> bool:
        """
        Delete a participant.

        Security considerations:
        - VPN credentials are deleted entirely, not recycled, as downloaded configs
          could still be in use even after user deletion
        - User is removed from Keycloak if integration is configured
        """
        participant = await self.get_participant(participant_id)
        if not participant:
            return False

        # Step 0: a parent/guardian being removed voids their minors' consent
        # (suspends them). Done first: it commits, so it must not run mid-delete.
        if participant.guarded_minors:
            from app.services.event_service import EventService
            from app.services import minor_service
            current_event = await EventService(self.session).get_current_event()
            if current_event is not None:
                await minor_service.guardian_participation_changed(
                    self.session, participant, current_event, "guardian_removed"
                )
            participant = await self.get_participant(participant_id)

        # Step 1: Delete transient records that should not survive user deletion.
        # Sessions and event participations have CASCADE + NOT NULL on user_id,
        # so they must be removed explicitly (SQLAlchemy ORM tries SET NULL before
        # DB CASCADE fires). Other records (participant_actions, tls_certificates,
        # cpe_certificates, email_queue, vpn_requests) use SET NULL and are kept
        # for the audit trail, minus the person's email/name copies (Step 4).

        # Delete sessions
        await self.session.execute(
            delete(Session).where(Session.user_id == participant_id)
        )

        # Delete event participations
        await self.session.execute(
            delete(EventParticipation).where(EventParticipation.user_id == participant_id)
        )

        # Step 2: Mark VPN credentials as permanently unavailable (security: don't recycle downloaded configs)
        # Keep credentials in database for audit trail, but mark as unavailable.
        # Even though the user is being removed, their VPN configs may still be in use.
        # The assigned_to_user_id will be set to NULL by CASCADE, but we explicitly mark unavailable.
        result = await self.session.execute(
            select(VPNCredential).where(VPNCredential.assigned_to_user_id == participant_id)
        )
        vpn_credentials = result.scalars().all()
        for vpn in vpn_credentials:
            vpn.is_available = False  # Never recycle
            vpn.is_active = False      # Mark as inactive

        # Step 3: Cancel pending/processing emails in queue
        from app.models.email_queue import EmailQueue, EmailQueueStatus
        await self.session.execute(
            update(EmailQueue)
            .where(
                EmailQueue.user_id == participant_id,
                EmailQueue.status.in_([EmailQueueStatus.PENDING, EmailQueueStatus.PROCESSING])
            )
            # The user is being deleted; their template variables (which can
            # hold credentials) are never needed again.
            .values(status=EmailQueueStatus.CANCELLED, custom_vars=None)
        )

        # Step 4: Remove the person's identifying copies everywhere else
        # (audit/email/VPN/instance/TLS/action snapshots, referrer-email copies,
        # Keycloak sync rows). Driven by the personal-data registry so deletion
        # and export cover the same tables. Must run before the user row goes,
        # while SET NULL foreign keys still point at the person.
        from app.services.personal_data_scrubber import PersonalDataScrubber
        await PersonalDataScrubber(self.session).scrub_user(participant)

        # Step 5: Queue Keycloak user deletion (the scrub above removed every
        # earlier sync entry for this user, synced or not).
        from app.models.password_sync_queue import PasswordSyncQueue, SyncOperation
        if participant.pandas_username:
            queue_entry = PasswordSyncQueue(
                user_id=participant.id,
                username=participant.pandas_username,
                operation=SyncOperation.DELETE_USER.value
            )
            self.session.add(queue_entry)

        # Step 6: Delete the participant from database
        await self.session.delete(participant)
        await self.session.commit()

        return True

    async def activate_participation(self, user: User, event, participation, now=None) -> bool:
        """
        Set up a confirmed participant's event access: event-service credentials,
        Keycloak sync, Discord invite, and the credentials email.

        Adults are activated as soon as they accept. A participant under 18 is
        activated only once valid guardian consent is recorded. Marks the
        participation activated; returns True if new credentials were issued.
        """
        from app.api.routes.public import (
            generate_password, generate_phonetic_password, generate_username, pwd_context,
        )
        from app.models.email_workflow import WorkflowTriggerEvent
        from app.services.workflow_service import WorkflowService

        db = self.session
        now = now or datetime.now(timezone.utc)
        # The role decides the Discord invite below. Load it explicitly: callers
        # (e.g. the guardian consent route) don't always eager-load it, and a lazy
        # load in async SQLAlchemy raises MissingGreenlet.
        await db.refresh(user, attribute_names=["role_obj"])

        # Generate credentials if not already set
        # Username: Only generate if missing (returning participants keep their existing username)
        if not user.pandas_username:
            user.pandas_username = await generate_username(user.first_name, user.last_name, db)

        # Password: Different behavior based on role
        # - Invitees: Always generate new password each year (for security)
        # - Sponsors: Keep existing password across years (only generate if missing)
        should_generate_password = False
        password_generation_reason = None

        if user.role == 'invitee':
            should_generate_password = True  # Always generate new password for invitees
            password_generation_reason = "invitee role (always regenerate)"
        elif not user.pandas_password:
            should_generate_password = True  # Generate for sponsors only if missing
            password_generation_reason = f"missing password (role: {user.role}, has_encrypted: {user._pandas_password_encrypted is not None})"

        if should_generate_password:
            logger.info(
                f"Generating password during confirmation for user {user.id} ({user.email}, role: {user.role}). "
                f"Reason: {password_generation_reason}"
            )
            password = generate_password(12)
            user.pandas_password = password  # Store plaintext for email (will be synced to Keycloak)
            user.password_hash = pwd_context.hash(password)  # Store hash for local auth
            user.password_phonetic = generate_phonetic_password(password)  # For easy communication
            user.keycloak_synced = False  # Reset sync status on credential change

            # New credentials: sessions from the old password must not survive.
            await revoke_user_sessions(db, [user.id])

            # Queue Keycloak sync
            from app.models.password_sync_queue import PasswordSyncQueue, SyncOperation
            from app.utils.encryption import encrypt_field
            queue_entry = PasswordSyncQueue(
                user_id=user.id,
                username=user.pandas_username,
                encrypted_password=encrypt_field(password),
                operation=SyncOperation.CREATE_USER.value
            )
            db.add(queue_entry)
        else:
            logger.info(
                f"Keeping existing password for user {user.id} ({user.email}, role: {user.role}) "
                f"during confirmation"
            )
            # Still sync existing credentials to Keycloak if not already synced
            if not user.keycloak_synced and user.pandas_username and user.pandas_password:
                from app.models.password_sync_queue import PasswordSyncQueue, SyncOperation
                from app.utils.encryption import encrypt_field
                queue_entry = PasswordSyncQueue(
                    user_id=user.id,
                    username=user.pandas_username,
                    encrypted_password=encrypt_field(user.pandas_password),
                    operation=SyncOperation.CREATE_USER.value
                )
                db.add(queue_entry)

        # Request a Discord invite if configured and the user has discord.view.
        # Cipherbot creates it (GET /api/bot/invites/pending-creation).
        user_perms = user.get_effective_permissions()
        if event and event.discord_channel_id and participation and "discord.view" in user_perms:
            if (get_settings().DISCORD_INVITE_ENABLED and not participation.discord_invite_code
                    and not participation.discord_invite_requested_at):
                participation.discord_invite_requested_at = now

        if participation is not None:
            participation.activated_at = now

        await db.commit()
        await db.refresh(user)

        # Credentials email. Sponsors/admins already received credentials at
        # account creation; only send when new credentials were generated.
        if should_generate_password:
            await WorkflowService(db).trigger_workflow(
                trigger_event=WorkflowTriggerEvent.USER_CONFIRMED,
                user_id=user.id,
                custom_vars={
                    "login_url": f"{get_settings().FRONTEND_URL}/login",
                    "event_name": event.name if event else "CyberX 2026",
                    "pandas_username": user.pandas_username,
                    "pandas_password": user.pandas_password,
                    "password_phonetic": user.password_phonetic
                },
                force=True  # Bypass 24h dedup — user just confirmed, always send credentials
            )
        else:
            logger.info(
                f"Skipping credential email for {user.role} {user.id} on confirmation — "
                f"credentials already sent at account creation"
            )
        return should_generate_password

    async def reset_password(
        self,
        participant_id: int,
        new_password: Optional[str] = None
    ) -> Tuple[bool, str]:
        """
        Reset a participant's password.

        Returns:
            Tuple of (success, new_password)
        """
        participant = await self.get_participant(participant_id)
        if not participant:
            return False, ""

        if not new_password:
            new_password = self._generate_password()

        from app.api.routes.public import generate_phonetic_password

        participant.pandas_password = new_password
        participant.password_hash = hash_password(new_password)
        participant.password_phonetic = generate_phonetic_password(new_password)
        participant.keycloak_synced = False
        participant.updated_at = datetime.now(timezone.utc)
        await revoke_user_sessions(self.session, [participant.id])

        # Queue password sync to Keycloak
        if participant.pandas_username:
            from app.models.password_sync_queue import PasswordSyncQueue, SyncOperation
            from app.utils.encryption import encrypt_field
            queue_entry = PasswordSyncQueue(
                user_id=participant.id,
                username=participant.pandas_username,
                encrypted_password=encrypt_field(new_password),
                operation=SyncOperation.UPDATE_PASSWORD.value
            )
            self.session.add(queue_entry)

        await self.session.commit()

        return True, new_password

    async def _apply_active_change(self, participant: User) -> None:
        """Side effects of a changed is_active, in the caller's transaction: sync
        the Keycloak account state and, on deactivation, end portal sessions (so a
        quick reactivation doesn't revive old cookies). Doesn't commit."""
        await queue_keycloak_state_sync(self.session, participant)
        if not participant.is_active:
            await revoke_user_sessions(self.session, [participant.id])

    async def _bulk_set_active(
        self, participant_ids: List[int], active: bool
    ) -> Tuple[int, List[int]]:
        """success_count counts participants found, changed or not."""
        success_count = 0
        failed_ids = []

        for pid in participant_ids:
            participant = await self.get_participant(pid)
            if participant:
                if participant.is_active != active:
                    participant.is_active = active
                    await self._apply_active_change(participant)
                success_count += 1
            else:
                failed_ids.append(pid)

        await self.session.commit()
        return success_count, failed_ids

    async def bulk_activate(self, participant_ids: List[int]) -> Tuple[int, List[int]]:
        """Activate multiple participants."""
        return await self._bulk_set_active(participant_ids, True)

    async def bulk_deactivate(self, participant_ids: List[int]) -> Tuple[int, List[int]]:
        """Deactivate multiple participants."""
        return await self._bulk_set_active(participant_ids, False)

    async def get_statistics(self, sponsor_id: Optional[int] = None) -> dict:
        """
        Get participant statistics.

        Args:
            sponsor_id: If provided, only count participants sponsored by this user
        """
        # Base filter for sponsor
        base_filter = []
        if sponsor_id is not None:
            base_filter.append(User.sponsor_id == sponsor_id)

        # Total count
        total_query = select(func.count(User.id))
        if base_filter:
            total_query = total_query.where(*base_filter)
        total_result = await self.session.execute(total_query)
        total = total_result.scalar()

        # Confirmed count - use EventParticipation for current event
        from app.services.event_service import EventService
        from app.models.event import ParticipationStatus
        from sqlalchemy import and_

        event_service = EventService(self.session)
        current_event = await event_service.get_current_event()

        if current_event:
            # Event-specific confirmed count
            confirmed_query = (
                select(func.count(User.id))
                .join(EventParticipation, and_(
                    EventParticipation.user_id == User.id,
                    EventParticipation.event_id == current_event.id
                ))
                .where(EventParticipation.status == ParticipationStatus.CONFIRMED.value)
            )
            if base_filter:
                confirmed_query = confirmed_query.where(*base_filter)
            confirmed_result = await self.session.execute(confirmed_query)
            confirmed = confirmed_result.scalar()
        else:
            # Fallback to legacy field if no active event
            confirmed_query = select(func.count(User.id)).where(User.confirmed == "YES")
            if base_filter:
                confirmed_query = confirmed_query.where(*base_filter)
            confirmed_result = await self.session.execute(confirmed_query)
            confirmed = confirmed_result.scalar()

        # Active count
        active_query = select(func.count(User.id)).where(User.is_active == True)
        if base_filter:
            active_query = active_query.where(*base_filter)
        active_result = await self.session.execute(active_query)
        active = active_result.scalar()

        # With VPN count - count distinct users who have at least one VPN
        if sponsor_id is not None:
            # Count sponsored participants who have at least one VPN
            vpn_result = await self.session.execute(
                select(func.count(func.distinct(VPNCredential.assigned_to_user_id)))
                .join(User, VPNCredential.assigned_to_user_id == User.id)
                .where(User.sponsor_id == sponsor_id)
                .where(VPNCredential.assigned_to_user_id.isnot(None))
            )
        else:
            # Count all users who have at least one VPN
            vpn_result = await self.session.execute(
                select(func.count(func.distinct(VPNCredential.assigned_to_user_id)))
                .where(VPNCredential.assigned_to_user_id.isnot(None))
            )
        with_vpn = vpn_result.scalar()

        # Role counts (only for full stats)
        admin_count = 0
        sponsor_count = 0
        invitee_count = 0
        chronic_non_participant_count = 0
        recommended_removal_count = 0

        if sponsor_id is None:
            admin_result = await self.session.execute(
                select(func.count(User.id)).where(User.role == UserRole.ADMIN.value)
            )
            admin_count = admin_result.scalar()

            sponsor_result = await self.session.execute(
                select(func.count(User.id)).where(User.role == UserRole.SPONSOR.value)
            )
            sponsor_count = sponsor_result.scalar()

            invitee_result = await self.session.execute(
                select(func.count(User.id)).where(User.role == UserRole.INVITEE.value)
            )
            invitee_count = invitee_result.scalar()

            # Count chronic non-participants and recommended removals
            # These require loading users with their participation records
            all_users_result = await self.session.execute(
                select(User).options(selectinload(User.event_participations))
            )
            all_users = all_users_result.scalars().all()
            for user in all_users:
                if user.is_chronic_non_participant:
                    chronic_non_participant_count += 1
                if user.should_recommend_removal:
                    recommended_removal_count += 1

        return {
            "total_invitees": total,
            "confirmed_count": confirmed,
            "unconfirmed_count": total - confirmed,
            "with_vpn_count": with_vpn,
            "without_vpn_count": total - with_vpn,
            "active_count": active,
            "inactive_count": total - active,
            "admin_count": admin_count,
            "sponsor_count": sponsor_count,
            "invitee_count": invitee_count,
            "chronic_non_participant_count": chronic_non_participant_count,
            "recommended_removal_count": recommended_removal_count
        }

    async def get_sponsored_participants(
        self,
        sponsor_id: int,
        page: int = 1,
        page_size: int = 50
    ) -> Tuple[List[User], int]:
        """Get all participants sponsored by a specific user."""
        return await self.list_participants(
            page=page,
            page_size=page_size,
            sponsor_id=sponsor_id
        )

    async def assign_sponsor(
        self,
        participant_id: int,
        sponsor_id: int
    ) -> Optional[User]:
        """Assign a sponsor to a participant."""
        participant = await self.get_participant(participant_id)
        if not participant:
            return None

        # Verify sponsor exists and has appropriate role
        sponsor = await self.get_sponsor(sponsor_id)
        if not sponsor:
            return None

        participant.sponsor_id = sponsor_id
        participant.updated_at = datetime.now(timezone.utc)
        await self.session.commit()
        await self.session.refresh(participant)

        return participant

    async def update_role(
        self,
        participant_id: int,
        new_role: str
    ) -> Optional[User]:
        """Update a user's role."""
        participant = await self.get_participant(participant_id)
        if not participant:
            return None

        participant.role = new_role
        # Keep is_admin in sync for legacy compatibility
        participant.is_admin = new_role == UserRole.ADMIN.value
        # Permissions (and the bot role roster) come from role_obj when set, so
        # a base-type change must move role_id too, or the two disagree (#52).
        # A custom role of the same base type is kept.
        current = (await self.session.get(Role, participant.role_id)) if participant.role_id else None
        if current is None or current.base_type != new_role:
            system_role = (await self.session.execute(
                select(Role).where(Role.base_type == new_role, Role.is_system == True)  # noqa: E712
            )).scalars().first()
            participant.role_id = system_role.id if system_role else None
            participant.permission_overrides = {}
        participant.updated_at = datetime.now(timezone.utc)
        await self.session.commit()
        await self.session.refresh(participant)

        return participant

    async def reset_workflow_state(
        self,
        participant_id: int,
        reset_event_participation: bool = True,
        reset_credentials: bool = False
    ) -> Optional[User]:
        """
        Reset workflow-related fields for a participant.

        Useful for:
        - Testing invitation flows
        - Re-inviting users for new event years
        - Recovering from workflow errors

        Resets:
        - Confirmation code and timestamps
        - Confirmed status (back to UNKNOWN)
        - Terms acceptance
        - All reminder timestamps
        - Password email timestamp
        - Optionally: EventParticipation for current event
        - Optionally: Credentials for invitees only (sponsors/admins keep theirs across events)

        Args:
            participant_id: ID of participant to reset
            reset_event_participation: If True, deletes EventParticipation for current event
            reset_credentials: If True, clears password fields for invitees so fresh
                credentials are generated on next confirmation. Sponsors/admins are
                unaffected — they keep credentials across events.

        Returns:
            Updated participant or None if not found
        """
        from app.services.event_service import EventService

        participant = await self.get_participant(participant_id)
        if not participant:
            return None

        # Generate new confirmation code
        participant.confirmation_code = secrets.token_urlsafe(32)

        # Reset confirmation fields
        participant.confirmation_sent_at = None
        participant.confirmed = 'UNKNOWN'
        participant.confirmed_at = None
        participant.decline_reason = None

        # Reset terms acceptance
        participant.terms_accepted = False
        participant.terms_accepted_at = None
        participant.terms_version = None

        # Reset reminder timestamps
        participant.reminder_1_sent_at = None
        participant.reminder_2_sent_at = None
        participant.reminder_3_sent_at = None

        # Reset email workflow timestamps
        participant.password_email_sent = None
        participant.invite_sent = None
        participant.invite_reminder_sent = None
        participant.last_invite_sent = None

        # Reset other workflow emails
        participant.survey_email_sent = None

        # Clear credentials for invitees only — sponsors/admins keep theirs across events
        if reset_credentials and participant.role == UserRole.INVITEE.value:
            participant.pandas_password = None
            participant.password_hash = None
            participant.password_phonetic = None
            await revoke_user_sessions(self.session, [participant.id])
            # Keep pandas_username — returning participants keep their username
            logger.info(
                f"Cleared credentials for invitee {participant_id} "
                f"(fresh credentials will be generated on next confirmation)"
            )

        participant.updated_at = datetime.now(timezone.utc)

        # Look up current event (needed for EP reset and auto-invite)
        event_service = EventService(self.session)
        current_event = await event_service.get_current_event()

        # Optionally reset EventParticipation for current event
        if reset_event_participation and current_event:
            # Delete EventParticipation record for current event
            delete_stmt = delete(EventParticipation).where(
                EventParticipation.user_id == participant_id,
                EventParticipation.event_id == current_event.id
            )
            await self.session.execute(delete_stmt)

            logger.info(
                f"Reset workflow state for participant {participant_id}: "
                f"deleted EventParticipation for event {current_event.id}"
            )

        await self.session.commit()
        await self.session.refresh(participant)

        logger.info(
            f"Reset workflow state for participant {participant_id} "
            f"(reset_event_participation={reset_event_participation}, "
            f"reset_credentials={reset_credentials}, role={participant.role})"
        )

        # Auto-queue invitation if event is active and registration is open
        if current_event and current_event.is_active and current_event.registration_open:
            try:
                from app.services.email_service import queue_invitation_email_for_user
                await queue_invitation_email_for_user(
                    user=participant,
                    event=current_event,
                    session=self.session,
                    force=True
                )
                logger.info(
                    f"Auto-queued invitation email for reset participant {participant_id} "
                    f"(event: {current_event.name})"
                )
            except Exception as e:
                logger.error(
                    f"Failed to auto-queue invitation for reset participant {participant_id}: {e}"
                )

        return participant

    async def bulk_reset_workflow_state(
        self,
        reset_event_participation: bool = True,
        reset_credentials: bool = False,
        roles: Optional[List[str]] = None,
        user_ids: Optional[List[int]] = None
    ) -> dict:
        """
        Reset workflow state for multiple participants at once.

        Used for preparing users for a new event year. Resets the same fields
        as reset_workflow_state() but in bulk.

        Args:
            reset_event_participation: If True, deletes EventParticipation for current event
            reset_credentials: If True, clears password fields for invitees only
            roles: Role filter (default: ['invitee', 'sponsor']). Admins are never included.
            user_ids: Optional list of specific user IDs to reset. If None, resets all
                matching users.

        Returns:
            Dict with affected_count, breakdown by role, and parameters used
        """
        from app.services.event_service import EventService

        if roles is None:
            roles = [UserRole.INVITEE.value, UserRole.SPONSOR.value]

        # Never allow admin reset via bulk
        roles = [r for r in roles if r != UserRole.ADMIN.value]

        # Query eligible users
        query = (
            select(User)
            .where(User.role.in_(roles))
            .where(User.is_active == True)
        )
        if user_ids:
            query = query.where(User.id.in_(user_ids))

        result = await self.session.execute(query)
        users = result.scalars().all()

        if not users:
            return {
                "affected_count": 0,
                "breakdown": {},
                "reset_event_participation": reset_event_participation,
                "reset_credentials": reset_credentials
            }

        # Reset each user's workflow fields and generate new confirmation codes
        now = datetime.now(timezone.utc)
        breakdown = {}
        affected_ids = []
        credentials_cleared_ids = []

        for user in users:
            user.confirmation_code = secrets.token_urlsafe(32)
            user.confirmation_sent_at = None
            user.confirmed = 'UNKNOWN'
            user.confirmed_at = None
            user.decline_reason = None

            user.terms_accepted = False
            user.terms_accepted_at = None
            user.terms_version = None

            user.reminder_1_sent_at = None
            user.reminder_2_sent_at = None
            user.reminder_3_sent_at = None

            user.password_email_sent = None
            user.invite_sent = None
            user.invite_reminder_sent = None
            user.last_invite_sent = None
            user.survey_email_sent = None

            if reset_credentials and user.role == UserRole.INVITEE.value:
                user.pandas_password = None
                user.password_hash = None
                user.password_phonetic = None
                credentials_cleared_ids.append(user.id)

            user.updated_at = now

            breakdown[user.role] = breakdown.get(user.role, 0) + 1
            affected_ids.append(user.id)

        # Users whose password was just cleared must not stay logged in.
        await revoke_user_sessions(self.session, credentials_cleared_ids)

        # Bulk delete EventParticipation records for current event
        if reset_event_participation:
            event_service = EventService(self.session)
            current_event = await event_service.get_current_event()

            if current_event and affected_ids:
                delete_stmt = delete(EventParticipation).where(
                    EventParticipation.user_id.in_(affected_ids),
                    EventParticipation.event_id == current_event.id
                )
                await self.session.execute(delete_stmt)

                logger.info(
                    f"Bulk reset: deleted EventParticipation records for "
                    f"{len(affected_ids)} users (event {current_event.id})"
                )

        await self.session.commit()

        logger.info(
            f"Bulk workflow reset complete: {len(affected_ids)} users reset "
            f"(breakdown: {breakdown}, reset_ep={reset_event_participation}, "
            f"reset_creds={reset_credentials})"
        )

        return {
            "affected_count": len(affected_ids),
            "affected_ids": affected_ids,
            "breakdown": breakdown,
            "reset_event_participation": reset_event_participation,
            "reset_credentials": reset_credentials
        }

    async def list_sponsors(self) -> List[User]:
        """Get all users who can be sponsors (admins and sponsors)."""
        result = await self.session.execute(
            select(User)
            .options(
                selectinload(User.sponsor),
                selectinload(User.event_participations)
            )
            .where(User.role.in_([UserRole.ADMIN.value, UserRole.SPONSOR.value]))
            .order_by(User.last_name, User.first_name)
        )
        return list(result.scalars().all())

    async def _generate_username(self, first_name: str, last_name: str) -> str:
        """
        Generate a pandas username from name with conflict resolution.

        Format: first_initial + lastname (e.g., jsmith for John Smith)
        If conflict exists, appends numbers (jsmith1, jsmith2, etc.)
        """
        from app.utils.name_utils import sanitize_username
        base = sanitize_username(first_name, last_name)

        # Check for conflicts and add number suffix if needed
        username = base
        counter = 1

        while True:
            # Check if username already exists
            result = await self.session.execute(
                select(User).where(User.pandas_username == username)
            )
            existing = result.scalar_one_or_none()

            if not existing:
                # Username is available
                return username

            # Username exists, try with number suffix
            # Ensure the username + number doesn't exceed 50 chars
            suffix = str(counter)
            max_base_len = 50 - len(suffix)
            username = f"{base[:max_base_len]}{suffix}"
            counter += 1

            # Safety check to prevent infinite loop
            if counter > 999:
                # Fallback to timestamp-based unique username
                import time
                timestamp = str(int(time.time()))[-6:]
                return f"{base[:44]}{timestamp}"

    def _generate_password(self, length: int = 12) -> str:
        """Generate a secure random password.

        Uses a safe special character set that avoids mis-interpretation by:
        - HTML/email clients: no &, <, >, ", '
        - Handlebars templates: no { }
        - Shells: no !, $, `, \\, |, ;
        """
        # Safe special chars: @#%^*
        safe_specials = "@#%^*"
        all_chars = string.ascii_letters + string.digits + safe_specials

        # Ensure at least one of each character type
        chars = [
            secrets.choice(string.ascii_uppercase),
            secrets.choice(string.ascii_lowercase),
            secrets.choice(string.digits),
            secrets.choice(safe_specials),
        ]
        chars.extend(secrets.choice(all_chars) for _ in range(length - 4))

        # Shuffle to avoid predictable first-4 pattern
        secrets.SystemRandom().shuffle(chars)
        return "".join(chars)
