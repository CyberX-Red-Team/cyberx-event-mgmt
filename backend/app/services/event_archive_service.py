"""Event archive cascade.

Archiving an event is a destructive multi-step operation that:
  - cancels scheduled APScheduler jobs tied to the event
  - terminates provider VMs (OpenStack/DigitalOcean) and soft-marks instance rows
  - hard-deletes the event's whole VPN pool (#46: every row with its event_id,
    plus legacy unscoped rows on its instances or participants), DB row + R2
    config file, in chunks with progress; a row whose file isn't deleted is
    kept and listed as a failure (rerun to retry). Unscoped rows not tied to
    the event are left and counted (vpn_unscoped_remaining)
  - hard-deletes TLS certificates (DB row + R2 cert bundle + R2 encrypted key)
  - tears down the per-event step-ca (sidecar container removal + R2 signing
    material); a chain whose sidecar isn't confirmed removed is kept for a retry
  - purges pending email queue rows whose user is an event participant
  - splits Discord invites: verified→null immediately; unverified→leave for the
    external Discord bot to revoke via GET/POST /api/bot/invites endpoints
  - expires the event's still-pending participant actions (status 'expired'),
    so the portal stops offering them and they can't be answered late (#48)
  - resets per-event workflow fields on participant User rows via the existing
    bulk_reset_workflow_state method (reset_event_participation=False,
    reset_credentials=False — we preserve history + pandas passwords), and
    clears User.confirmed_in_person (set by answering an in_person_attendance
    action; it's global, so it must not carry into the next event)
  - clears pending credential PasswordSyncQueue rows (create_user /
    update_password) for participants and flips User.keycloak_synced=False on
    those users. Pending enable_user/disable_user rows are kept: the event's
    Keycloak may still be up, so a deactivated user must still be disabled
    there. They hold no password, and the daily data_retention job expires
    them after 14 days.
  - detaches instance templates by nulling their event_id (templates become
    reusable across events)
  - removes redirectors tied to the event so they drop out of every UI:
    platform-provisioned ones (linked to an instance this cascade terminated)
    and BYOD ones (owned by an event participant). DB records only — the
    StreamConfig children cascade and the stored Fernet SSH keys go with the
    row. NO remote SSH/nginx teardown is performed: a platform redirector's
    box is the instance already destroyed above, and a BYOD redirector's box
    belongs to the participant and must never be touched.

Unarchiving does not restore expired actions or confirmed_in_person.

Preserved on archive:
  - CPECertificate, ParticipantAction, AuditLog, InstanceTemplate (row kept),
    EventParticipation rows, PasswordSyncQueue(synced=True), pending
    PasswordSyncQueue enable_user/disable_user rows, User identity
    fields. Redirectors NOT tied to the event (no event-instance link and not
    owned by a participant — e.g. standalone admin infrastructure) are left
    intact.

Every external call wraps its own idempotency (404/NoSuchKey → success) and
honors STAGING_STUB_EXTERNALS which short-circuits the real API call while
leaving DB mutations intact (an escape hatch for staging; off since staging got
its own bucket and DigitalOcean droplets are tagged by environment).
"""
import logging
from datetime import datetime, timezone
from typing import Awaitable, Callable, Optional

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.models.email_queue import EmailQueue, EmailQueueStatus
from app.models.event import Event, EventParticipation
from app.models.instance import Instance
from app.models.instance_template import InstanceTemplate
from app.models.password_sync_queue import PasswordSyncQueue, SyncOperation
from app.models.redirector import Redirector
from app.models.tls_certificate import CAChain, TLSCertificate
from app.models.user import User
from app.models.vpn import VPNCredential
from app.services.audit_service import AuditService
from app.services.email_queue_service import EmailQueueService
from app.services.instance_service import InstanceService
from app.services.participant_service import ParticipantService
from app.services.stepca_service import StepCAService, certificate_r2_keys
from app.services.vpn_delete_service import delete_credentials_chunked
from app.tasks.scheduler import get_scheduler
from app.utils.external_stubs import externals_stubbed
from app.utils.r2_client import R2Client

logger = logging.getLogger(__name__)

# Cap on per-file VPN failure lines in the archive job's failures list.
MAX_VPN_FAILURE_LINES = 20

# Pending sync rows that archive purges (they carry an encrypted password).
_CREDENTIAL_OPERATIONS = (SyncOperation.CREATE_USER.value, SyncOperation.UPDATE_PASSWORD.value)


class EventArchiveService:
    """Orchestrates the full archive cascade for an event."""

    # Step labels, in cascade order (also the progress "step" values).
    STEPS = ("jobs", "instances", "vpn", "tls", "ca", "emails", "discord",
             "actions", "reset", "sync", "templates", "redirectors", "finalize")

    def __init__(self, session: AsyncSession):
        self.session = session
        # Items that did not go through (instances the provider didn't confirm,
        # CA chains whose sidecar wasn't removed). Filled during a real run.
        self.failures: list[str] = []
        self._progress: Optional[Callable[[str, dict], Awaitable[None]]] = None
        self._progress_state: dict = {}

    async def _report(self, step: str, **extra) -> None:
        """Tell the progress callback (if any) which step is running. Never fails the cascade."""
        if not self._progress:
            return
        if extra:
            self._progress_state[step] = extra
        try:
            await self._progress(step, dict(self._progress_state))
        except Exception as e:  # progress is best-effort
            logger.warning("Archive progress update failed: %s", e)

    async def archive(
        self,
        event_id: int,
        *,
        dry_run: bool = False,
        actor_user_id: Optional[int] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
        progress: Optional[Callable[[str, dict], Awaitable[None]]] = None,
    ) -> dict:
        """Run the archive cascade. When dry_run=True, mutations are skipped
        but counts are still computed for the preview modal.

        progress: optional ``async (step, state)`` callback, awaited before each
        step (and after each terminated instance); see archive_job_service.
        Failed items are collected in ``self.failures``.

        Returns a counts dict with keys:
            jobs_cancelled, instances_terminated, vpn_creds_deleted,
            vpn_unscoped_remaining (unscoped VPN rows left behind; a warning),
            tls_certs_deleted, ca_chains_destroyed, emails_purged,
            invites_nulled_used, invites_queued_for_bot, actions_expired,
            users_reset, in_person_cleared, sync_queue_cleared,
            templates_detached, participant_count
        """
        event = await self.session.get(Event, event_id)
        if not event:
            raise ValueError(f"Event {event_id} not found")

        # Snapshot participant ids (plain ints) before any mutation, so we
        # don't depend on ORM objects that a mid-cascade rollback could detach.
        participant_user_ids = list(
            (
                await self.session.execute(
                    select(EventParticipation.user_id).where(
                        EventParticipation.event_id == event_id
                    )
                )
            ).scalars().all()
        )

        counts = {
            "jobs_cancelled": 0,
            "instances_terminated": 0,
            "instances_failed": 0,
            "vpn_creds_deleted": 0,
            "vpn_unscoped_remaining": 0,
            "tls_certs_deleted": 0,
            "ca_chains_destroyed": 0,
            "emails_purged": 0,
            "invites_nulled_used": 0,
            "invites_queued_for_bot": 0,
            "actions_expired": 0,
            "users_reset": 0,
            "in_person_cleared": 0,
            "sync_queue_cleared": 0,
            "templates_detached": 0,
            "redirectors_removed_platform": 0,
            "redirectors_removed_byod": 0,
            "participant_count": len(participant_user_ids),
        }

        # Every step is best-effort: _safe logs the failure, rolls back any
        # poisoned transaction, and returns a default so the cascade always
        # proceeds to the archive-flag + audit steps. This prevents a single
        # step crash from leaving infra deleted but the event un-archived.
        self._progress = None if dry_run else progress
        await self._report("jobs")
        counts["jobs_cancelled"] = await self._safe(
            "jobs", self._cancel_scheduler_jobs(event_id, dry_run))

        instance_ids = await self._safe(
            "collect_instances", self._collect_instance_ids(event_id), default=[])
        await self._report("instances", done=0, total=len(instance_ids))
        terminated, instance_failures = await self._safe(
            "instances", self._terminate_instances(instance_ids, dry_run), default=(0, []))
        counts["instances_terminated"] = terminated
        counts["instances_failed"] = len(instance_failures)
        self.failures.extend(instance_failures)

        vpn_ids = await self._safe(
            "collect_vpn", self._collect_vpn_ids(event_id, participant_user_ids),
            default=[])
        counts["vpn_unscoped_remaining"] = await self._safe(
            "count_unscoped_vpn", self._count_unscoped_remaining(vpn_ids))
        await self._report("vpn", done=0, total=len(vpn_ids))
        counts["vpn_creds_deleted"] = await self._safe(
            "vpn", self._delete_vpn_credentials(vpn_ids, dry_run))

        await self._report("tls")
        counts["tls_certs_deleted"] = await self._safe(
            "tls", self._delete_tls_certificates(event_id, dry_run))
        await self._report("ca")
        counts["ca_chains_destroyed"] = await self._safe(
            "ca", self._teardown_ca_chains(event_id, dry_run))
        await self._report("emails")
        counts["emails_purged"] = await self._safe(
            "emails", self._purge_email_queue(participant_user_ids, dry_run))

        await self._report("discord")
        nulled_used, queued_for_bot = await self._safe(
            "discord", self._handle_discord_invites(event_id, dry_run), default=(0, 0))
        counts["invites_nulled_used"] = nulled_used
        counts["invites_queued_for_bot"] = queued_for_bot

        await self._report("actions")
        counts["actions_expired"] = await self._safe(
            "actions", self._expire_pending_actions(event_id, dry_run))

        await self._report("reset")
        counts["users_reset"] = await self._safe(
            "reset", self._reset_participants(participant_user_ids, dry_run))
        counts["in_person_cleared"] = await self._safe(
            "in_person", self._clear_in_person(participant_user_ids, dry_run))
        await self._report("sync")
        counts["sync_queue_cleared"] = await self._safe(
            "sync", self._clear_keycloak_sync(participant_user_ids, dry_run))
        await self._report("templates")
        counts["templates_detached"] = await self._safe(
            "templates", self._detach_templates(event_id, dry_run))

        await self._report("redirectors")
        plat_removed, byod_removed = await self._safe(
            "redirectors",
            self._remove_redirectors(event_id, participant_user_ids, dry_run),
            default=(0, 0),
        )
        counts["redirectors_removed_platform"] = plat_removed
        counts["redirectors_removed_byod"] = byod_removed

        # 10. Archive flags + audit (skipped on dry_run). Re-fetch the event in
        # case an earlier step's rollback expired the original instance.
        if not dry_run:
            await self._report("finalize")
            event = await self.session.get(Event, event_id)
            event.is_archived = True
            event.archived_at = datetime.now(timezone.utc)
            await self.session.commit()

            audit = AuditService(self.session)
            extra = dict(counts)
            if externals_stubbed():
                extra["externals_stubbed"] = True
            if instance_failures:
                # Instances the provider would not confirm deleted. Their rows
                # are left in place and may still be running - check the cloud
                # console, then delete them individually (force if needed).
                extra["instance_failures"] = instance_failures
            if self.failures:
                extra["failures"] = list(self.failures)
            await audit.log_event_archive(
                user_id=actor_user_id or 0,
                event_id=event_id,
                ip_address=ip_address,
                user_agent=user_agent,
                extra_details=extra,
            )

        return counts

    async def _safe(self, label: str, coro, default=0):
        """Await a step coroutine; on failure log, roll back any poisoned
        transaction so later steps can still commit, and return default."""
        try:
            return await coro
        except Exception as e:
            logger.error("Archive step '%s' failed: %s", label, e)
            try:
                await self.session.rollback()
            except Exception:
                pass
            return default

    async def _collect_instance_ids(self, event_id: int) -> list[int]:
        return list(
            (
                await self.session.execute(
                    select(Instance.id).where(
                        Instance.event_id == event_id,
                        Instance.status != "DELETED",
                    )
                )
            ).scalars().all()
        )

    # ------------------------------------------------------------------
    # Step helpers. Each wraps its body in try/except: a step's failure
    # is logged but does not abort the cascade — the next step still runs.
    # ------------------------------------------------------------------

    async def _cancel_scheduler_jobs(self, event_id: int, dry_run: bool) -> int:
        try:
            scheduler = get_scheduler()
            found = 0
            for suffix in ("test", "prod"):
                job_id = f"invitation_emails_event_{event_id}_{suffix}"
                if scheduler.get_job(job_id):
                    found += 1
                    if not dry_run:
                        try:
                            scheduler.remove_job(job_id)
                        except Exception as e:  # JobLookupError or similar
                            logger.info("Job %s already absent: %s", job_id, e)
            return found
        except Exception as e:
            logger.error("Failed to cancel scheduler jobs for event %d: %s", event_id, e)
            return 0

    async def _terminate_instances(
        self, instance_ids: list[int], dry_run: bool
    ) -> tuple[int, list[str]]:
        """Returns (terminated, failures). A failure is an instance the
        provider did not confirm deleted; its row is left in place."""
        if not instance_ids:
            return 0, []
        if dry_run:
            return len(instance_ids), []
        try:
            service = InstanceService(self.session)
            async def on_progress(done: int, total: int) -> None:
                await self._report("instances", done=done, total=total)

            successes, errors = await service.bulk_delete_instances(instance_ids, on_progress=on_progress)
            for err in errors:
                logger.warning("Instance termination error during archive: %s", err)
            return successes, errors
        except Exception as e:
            logger.error("Instance termination failed: %s", e)
            return 0, [f"instance termination step failed: {e}"]

    async def _collect_vpn_ids(
        self, event_id: int, participant_user_ids: list[int]
    ) -> list[int]:
        """The event's whole VPN pool (#46), plus legacy unscoped rows
        (``event_id IS NULL``) on any of its instances, deleted ones included,
        or held by its participants. Rows scoped to another event are never
        touched, even when a participant of this event holds them."""
        all_instance_ids = select(Instance.id).where(Instance.event_id == event_id)
        legacy = [VPNCredential.assigned_to_instance_id.in_(all_instance_ids)]
        if participant_user_ids:
            legacy.append(VPNCredential.assigned_to_user_id.in_(participant_user_ids))
        rows = (
            await self.session.execute(
                select(VPNCredential.id).where(or_(
                    VPNCredential.event_id == event_id,
                    and_(VPNCredential.event_id.is_(None), or_(*legacy)),
                )).order_by(VPNCredential.id)
            )
        ).scalars().all()
        return list(rows)

    async def _count_unscoped_remaining(self, collected_ids: list[int]) -> int:
        """Unscoped rows this archive won't delete (shown as a warning)."""
        unscoped = (
            await self.session.execute(
                select(func.count()).select_from(VPNCredential)
                .where(VPNCredential.event_id.is_(None))
            )
        ).scalar() or 0
        if not collected_ids:
            return unscoped
        collected_unscoped = 0
        for start in range(0, len(collected_ids), 1000):  # bounded IN lists
            collected_unscoped += (
                await self.session.execute(
                    select(func.count()).select_from(VPNCredential).where(
                        VPNCredential.event_id.is_(None),
                        VPNCredential.id.in_(collected_ids[start:start + 1000]),
                    )
                )
            ).scalar() or 0
        return unscoped - collected_unscoped

    async def _delete_vpn_credentials(self, vpn_ids: list[int], dry_run: bool) -> int:
        """Delete rows and their R2 files in chunks, reporting progress per
        chunk (the heartbeat keeps a long delete from looking stale). A row
        whose file wasn't deleted is kept and listed in ``self.failures``, so
        the job ends partial and a rerun retries it."""
        if not vpn_ids:
            return 0
        if dry_run:
            return len(vpn_ids)

        async def on_chunk(done: int, total: int, _chunk) -> None:
            await self._report("vpn", done=done, total=total)

        r2 = R2Client.from_settings()
        result = await delete_credentials_chunked(
            self.session, vpn_ids, r2.delete_object,
            parallelism=get_settings().VPN_IMPORT_R2_PARALLELISM,
            on_chunk=on_chunk,
            keep_rows_on_r2_failure=True,
        )
        keys = result.failed_keys
        for key in keys[:MAX_VPN_FAILURE_LINES]:
            self.failures.append(f"VPN config file not deleted (row kept): {key}")
        if len(keys) > MAX_VPN_FAILURE_LINES:
            self.failures.append(
                f"...and {len(keys) - MAX_VPN_FAILURE_LINES} more VPN config files not deleted"
            )
        return len(result.deleted_ids)

    async def _delete_tls_certificates(self, event_id: int, dry_run: bool) -> int:
        certs = (
            await self.session.execute(
                select(TLSCertificate).where(TLSCertificate.event_id == event_id)
            )
        ).scalars().all()
        if not certs:
            return 0
        if dry_run:
            return len(certs)
        try:
            stepca = StepCAService()
            deleted = 0
            for cert in certs:
                # bundle, private key and the <cn>.ca-chain.crt written beside them
                for key in certificate_r2_keys(cert):
                    stepca.delete_from_r2(key)
                await self.session.delete(cert)
                deleted += 1
            await self.session.commit()
            return deleted
        except Exception as e:
            logger.error("TLS certificate deletion failed: %s", e)
            return 0

    async def _teardown_ca_chains(self, event_id: int, dry_run: bool) -> int:
        chains = (
            await self.session.execute(
                select(CAChain).where(CAChain.event_id == event_id)
            )
        ).scalars().all()
        if not chains:
            return 0
        if dry_run:
            return len(chains)
        destroyed = 0
        stepca = StepCAService()
        for chain in chains:
            try:
                await stepca.delete_instance(chain, self.session)
                if chain.signing_cert_r2_key:
                    stepca.delete_from_r2(chain.signing_cert_r2_key)
                if chain.signing_key_r2_key:
                    stepca.delete_from_r2(chain.signing_key_r2_key)
                if chain.ca_chain_r2_key:
                    stepca.delete_from_r2(chain.ca_chain_r2_key)
                await self.session.delete(chain)
                destroyed += 1
            except Exception as e:
                logger.error("CA chain %d teardown failed: %s", chain.id, e)
                self.failures.append(f"CA chain {chain.id} ({chain.name}): {e}")
        try:
            await self.session.commit()
        except Exception as e:
            logger.error("CA chain commit failed: %s", e)
        return destroyed

    async def _purge_email_queue(
        self, participant_user_ids: list[int], dry_run: bool
    ) -> int:
        if not participant_user_ids:
            return 0
        try:
            rows = (
                await self.session.execute(
                    select(EmailQueue.id).where(
                        EmailQueue.user_id.in_(participant_user_ids),
                        EmailQueue.status == EmailQueueStatus.PENDING,
                    )
                )
            ).scalars().all()
            email_ids = list(rows)
            if not email_ids:
                return 0
            if dry_run:
                return len(email_ids)
            service = EmailQueueService(self.session)
            cancelled, _failed = await service.bulk_cancel_emails(email_ids)
            return cancelled
        except Exception as e:
            logger.error("Email queue purge failed: %s", e)
            return 0

    async def _handle_discord_invites(
        self, event_id: int, dry_run: bool
    ) -> tuple[int, int]:
        parts = (
            await self.session.execute(
                select(EventParticipation).where(
                    EventParticipation.event_id == event_id,
                    EventParticipation.discord_invite_code.is_not(None),
                )
            )
        ).scalars().all()
        nulled_used = 0
        queued_for_bot = 0
        for p in parts:
            if p.discord_verified_at is not None:
                nulled_used += 1
                if not dry_run:
                    # Used invite: already consumed on Discord's side.
                    p.discord_invite_code = None
            else:
                # Leave populated so the external bot can pick it up via
                # /api/bot/invites/pending-revocation and revoke via Discord API.
                queued_for_bot += 1
        if not dry_run:
            # Replaced codes the bot already revoked: no longer needed once archived
            # (a late report of one is refused anyway: the event is archived).
            from sqlalchemy import update
            try:
                await self.session.execute(
                    update(EventParticipation)
                    .where(
                        EventParticipation.event_id == event_id,
                        EventParticipation.discord_invite_replaced_revoked_at.is_not(None),
                    )
                    .values(discord_invite_replaced_code=None, discord_invite_replaced_revoked_at=None)
                )
                await self.session.commit()
            except Exception as e:
                logger.error("Discord invite null commit failed: %s", e)
                await self.session.rollback()
        return nulled_used, queued_for_bot

    async def _expire_pending_actions(self, event_id: int, dry_run: bool) -> int:
        """Mark the event's still-pending actions 'expired'. Answered and
        cancelled actions are kept as they are. Idempotent (a resumed archive
        finds nothing left to expire)."""
        from sqlalchemy import func
        from app.models.participant_action import ActionStatus, ParticipantAction

        where = (
            ParticipantAction.event_id == event_id,
            ParticipantAction.status == ActionStatus.PENDING.value,
        )
        count = (await self.session.execute(
            select(func.count(ParticipantAction.id)).where(*where)
        )).scalar_one()
        if dry_run or not count:
            return count
        await self.session.execute(
            update(ParticipantAction).where(*where).values(status=ActionStatus.EXPIRED.value)
        )
        await self.session.commit()
        return count

    async def _clear_in_person(self, participant_user_ids: list[int], dry_run: bool) -> int:
        """Clear the global confirmed_in_person flag for this event's participants
        (admins included), so it doesn't carry into the next event."""
        if not participant_user_ids:
            return 0
        from sqlalchemy import func

        where = (User.id.in_(participant_user_ids), User.confirmed_in_person.is_(True))
        count = (await self.session.execute(
            select(func.count(User.id)).where(*where)
        )).scalar_one()
        if dry_run or not count:
            return count
        await self.session.execute(update(User).where(*where).values(confirmed_in_person=False))
        await self.session.commit()
        return count

    async def _reset_participants(
        self, participant_user_ids: list[int], dry_run: bool
    ) -> int:
        if not participant_user_ids:
            return 0
        if dry_run:
            # Approximate count — reset excludes ADMINs. Query to be accurate.
            from app.models.user import UserRole

            rows = (
                await self.session.execute(
                    select(User.id).where(
                        User.id.in_(participant_user_ids),
                        User.role != UserRole.ADMIN.value,
                    )
                )
            ).scalars().all()
            return len(list(rows))
        try:
            service = ParticipantService(self.session)
            result = await service.bulk_reset_workflow_state(
                reset_event_participation=False,
                reset_credentials=False,
                user_ids=participant_user_ids,
            )
            return result.get("affected_count", 0)
        except Exception as e:
            logger.error("Participant workflow reset failed: %s", e)
            return 0

    async def _clear_keycloak_sync(
        self, participant_user_ids: list[int], dry_run: bool
    ) -> int:
        if not participant_user_ids:
            return 0
        try:
            pending = (
                await self.session.execute(
                    select(PasswordSyncQueue.id).where(
                        PasswordSyncQueue.user_id.in_(participant_user_ids),
                        PasswordSyncQueue.synced == False,  # noqa: E712
                        PasswordSyncQueue.operation.in_(_CREDENTIAL_OPERATIONS),
                    )
                )
            ).scalars().all()
            cleared = len(list(pending))
            if dry_run:
                return cleared
            if cleared:
                await self.session.execute(
                    delete(PasswordSyncQueue).where(
                        PasswordSyncQueue.user_id.in_(participant_user_ids),
                        PasswordSyncQueue.synced == False,  # noqa: E712
                        PasswordSyncQueue.operation.in_(_CREDENTIAL_OPERATIONS),
                    )
                )
            await self.session.execute(
                update(User)
                .where(User.id.in_(participant_user_ids))
                .values(keycloak_synced=False)
            )
            await self.session.commit()
            return cleared
        except Exception as e:
            logger.error("Keycloak sync clear failed: %s", e)
            return 0

    async def _detach_templates(self, event_id: int, dry_run: bool) -> int:
        try:
            rows = (
                await self.session.execute(
                    select(InstanceTemplate.id).where(
                        InstanceTemplate.event_id == event_id
                    )
                )
            ).scalars().all()
            count = len(list(rows))
            if dry_run or count == 0:
                return count
            await self.session.execute(
                update(InstanceTemplate)
                .where(InstanceTemplate.event_id == event_id)
                .values(event_id=None)
            )
            await self.session.commit()
            return count
        except Exception as e:
            logger.error("Template detach failed: %s", e)
            return 0

    async def _remove_redirectors(
        self, event_id: int, participant_user_ids: list[int], dry_run: bool
    ) -> tuple[int, int]:
        """Delete redirector DB records tied to the event so they leave every UI.

        Two classes are in scope:
          - platform-provisioned: ``instance_id`` points at one of THIS event's
            instances (the box this cascade already terminated).
          - BYOD: ``instance_id IS NULL`` and ``owner_id`` is an event
            participant (the participant's own box).

        Deletion is DB-only and DB-agnostic: we eager-load ``stream_configs`` and
        ORM-delete each row so the ``all, delete-orphan`` cascade removes the
        children (and the row carries off its Fernet-encrypted SSH key). No
        remote SSH/nginx call is ever made — platform boxes are already gone and
        BYOD boxes must not be touched, so STAGING_STUB_EXTERNALS is irrelevant
        here. Returns ``(platform_removed, byod_removed)``.
        """
        event_instance_ids = list(
            (
                await self.session.execute(
                    select(Instance.id).where(Instance.event_id == event_id)
                )
            ).scalars().all()
        )

        conds = []
        if event_instance_ids:
            conds.append(Redirector.instance_id.in_(event_instance_ids))
        if participant_user_ids:
            conds.append(
                and_(
                    Redirector.instance_id.is_(None),
                    Redirector.owner_id.in_(participant_user_ids),
                )
            )
        if not conds:
            return (0, 0)

        try:
            redirectors = (
                await self.session.execute(
                    select(Redirector)
                    .options(selectinload(Redirector.stream_configs))
                    .where(or_(*conds))
                )
            ).scalars().all()
            if not redirectors:
                return (0, 0)

            # instance_id present ⇒ platform-provisioned; NULL ⇒ BYOD. The two
            # WHERE branches are mutually exclusive, so this classification is exact.
            platform = sum(1 for r in redirectors if r.instance_id is not None)
            byod = len(redirectors) - platform
            if dry_run:
                return (platform, byod)

            for r in redirectors:
                await self.session.delete(r)
            await self.session.commit()
            return (platform, byod)
        except Exception as e:
            logger.error("Redirector removal failed: %s", e)
            return (0, 0)

    # ------------------------------------------------------------------
    # Unarchive: flag-only. Cannot restore torn-down infrastructure.
    # ------------------------------------------------------------------

    async def unarchive(
        self,
        event_id: int,
        *,
        actor_user_id: Optional[int] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> Event:
        event = await self.session.get(Event, event_id)
        if not event:
            raise ValueError(f"Event {event_id} not found")
        event.is_archived = False
        event.archived_at = None
        await self.session.commit()

        audit = AuditService(self.session)
        await audit.log_event_unarchive(
            user_id=actor_user_id or 0,
            event_id=event_id,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        return event
