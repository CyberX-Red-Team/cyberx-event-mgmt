"""Keycloak credential sync service.

Manages an encrypted queue of credential changes that need to be pushed
to Keycloak when it becomes available. Supports create, update, and delete
operations with retry logic.

Account state (enabled/disabled) is queued as ENABLE_USER / DISABLE_USER rows.
These rows don't carry the state themselves: processing applies the user's
*current* desired state (``desired_keycloak_enabled``), so their order doesn't
matter and at most one pending state row per user is kept.
"""
import logging
from datetime import datetime, timezone
from typing import Optional

import httpx
from sqlalchemy import select, func, case
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.event import Event
from app.models.password_sync_queue import PasswordSyncQueue, SyncOperation
from app.models.user import User
from app.utils.encryption import encrypt_field, decrypt_field

logger = logging.getLogger(__name__)

# Pending rows of one family supersede each other; rows of different families
# never do (a state change must not overwrite a pending password, and v.v.).
_SYNC_FAMILIES = (
    frozenset({SyncOperation.CREATE_USER.value, SyncOperation.UPDATE_PASSWORD.value}),  # credentials
    frozenset({SyncOperation.ENABLE_USER.value, SyncOperation.DISABLE_USER.value}),     # state
    frozenset({SyncOperation.DELETE_USER.value}),
)
STATE_OPERATIONS = (SyncOperation.ENABLE_USER.value, SyncOperation.DISABLE_USER.value)


def _http_client(**kwargs) -> httpx.AsyncClient:
    """Every Keycloak HTTP call goes through here (tests swap in a MockTransport)."""
    return httpx.AsyncClient(**kwargs)


async def keycloak_event(db: AsyncSession) -> Optional[Event]:
    """Event the connected Keycloak belongs to: the active event, else the latest
    non-archived one (its Keycloak may still be up for a few days after the event)."""
    event = (await db.execute(
        select(Event).where(Event.is_active.is_(True))
        .order_by(Event.year.desc(), Event.id.desc()).limit(1)
    )).scalar_one_or_none()
    if event is not None:
        return event
    return (await db.execute(
        select(Event).where(Event.is_archived.isnot(True))
        .order_by(Event.year.desc(), Event.id.desc()).limit(1)
    )).scalar_one_or_none()


async def desired_keycloak_enabled(
    db: AsyncSession, user: Optional[User], event: Optional[Event] = None
) -> bool:
    """Should this user's Keycloak account be enabled? Active, and cleared for the
    event (adults always; minors need an activated, unsuspended participation and
    valid guardian consent)."""
    if user is None or not user.is_active:
        return False
    event = event or await keycloak_event(db)
    from app.services.minor_service import participant_is_cleared  # lazy: avoids an import cycle
    return await participant_is_cleared(db, user, event)


async def queue_keycloak_state_sync(
    db: AsyncSession, user: User, event: Optional[Event] = None
) -> None:
    """Queue ENABLE_USER/DISABLE_USER for the user's current desired state.

    Only when Keycloak sync is configured (PASSWORD_SYNC_ENABLED and KEYCLOAK_URL,
    the cron job's gate), and only for users with a Keycloak username. Doesn't commit.
    """
    settings = get_settings()
    if not (settings.PASSWORD_SYNC_ENABLED and settings.KEYCLOAK_URL):
        return
    if not user.pandas_username:  # no Keycloak account was ever made
        return
    await db.flush()  # prod sessions don't autoflush; the rule reads participations
    enabled = await desired_keycloak_enabled(db, user, event)
    op = SyncOperation.ENABLE_USER if enabled else SyncOperation.DISABLE_USER
    await KeycloakSyncService(db).queue_user_sync(user.id, user.pandas_username, None, op)


async def queue_keycloak_password_sync(db: AsyncSession, user: User, password: str) -> bool:
    """Queue UPDATE_PASSWORD so the user's Keycloak password matches the portal's.

    Same gate as queue_keycloak_state_sync: only when Keycloak sync is configured
    (PASSWORD_SYNC_ENABLED and KEYCLOAK_URL) and the user has a Keycloak username.
    Marks the user unsynced. Doesn't commit. Returns whether a row was queued.
    """
    settings = get_settings()
    if not (settings.PASSWORD_SYNC_ENABLED and settings.KEYCLOAK_URL):
        return False
    if not user.pandas_username:  # no Keycloak account was ever made
        return False
    await KeycloakSyncService(db).queue_user_sync(
        user.id, user.pandas_username, password, SyncOperation.UPDATE_PASSWORD
    )
    user.keycloak_synced = False
    return True


class KeycloakSyncService:
    """Service for syncing user credentials to Keycloak."""

    def __init__(self, session: AsyncSession):
        self.session = session
        self.settings = get_settings()

    async def queue_user_sync(
        self,
        user_id: int,
        username: str,
        password: Optional[str],
        operation: SyncOperation
    ):
        """
        Queue a credential sync operation for Keycloak.

        For CREATE_USER and UPDATE_PASSWORD, the password is encrypted
        before storage. For DELETE_USER, password is not needed.

        If unsynced entries of the same family (credentials, state, delete)
        already exist for this user, the newest is updated (upsert) and any
        older ones are removed. Rows of other families are left alone.
        """
        encrypted_password = None
        if password and operation != SyncOperation.DELETE_USER:
            encrypted_password = encrypt_field(password)

        # Existing unsynced entries of the same family for this user
        family = next(f for f in _SYNC_FAMILIES if operation.value in f)
        rows = (await self.session.execute(
            select(PasswordSyncQueue).where(
                PasswordSyncQueue.user_id == user_id,
                PasswordSyncQueue.synced == False,  # noqa: E712
                PasswordSyncQueue.operation.in_(family),
            ).order_by(PasswordSyncQueue.id)
        )).scalars().all()
        existing = rows[-1] if rows else None
        for extra in rows[:-1]:
            await self.session.delete(extra)  # superseded by the newest row of the family

        if existing:
            existing.username = username
            existing.encrypted_password = encrypted_password
            existing.operation = operation.value
            existing.retry_count = 0
            existing.last_error = None
            existing.created_at = datetime.now(timezone.utc)
            logger.info(
                f"Updated existing sync queue entry for user {user_id} "
                f"(operation: {operation.value})"
            )
        else:
            entry = PasswordSyncQueue(
                user_id=user_id,
                username=username,
                encrypted_password=encrypted_password,
                operation=operation.value
            )
            self.session.add(entry)
            logger.info(
                f"Queued sync operation for user {user_id} "
                f"(operation: {operation.value})"
            )

    async def process_sync_queue(self) -> dict:
        """
        Process all pending sync queue entries.

        Attempts to push each entry to Keycloak. On success, marks as synced
        and updates the user's keycloak_synced flag. On failure, increments
        retry count.

        Returns:
            Dict with synced/failed/skipped counts.
        """
        max_retries = self.settings.PASSWORD_SYNC_MAX_RETRIES

        result = await self.session.execute(
            select(PasswordSyncQueue).where(
                PasswordSyncQueue.synced == False,
                PasswordSyncQueue.retry_count < max_retries
            ).order_by(PasswordSyncQueue.created_at)
        )
        pending = result.scalars().all()

        if not pending:
            return {"synced": 0, "failed": 0, "skipped": 0}

        # Pre-flight: check if Keycloak is reachable
        keycloak_available = await self.check_keycloak_health()
        if not keycloak_available:
            logger.warning("Keycloak is not reachable - skipping sync processing")
            return {"synced": 0, "failed": 0, "skipped": len(pending)}

        # Get admin token once for all operations
        try:
            admin_token = await self._get_admin_token()
        except Exception as e:
            logger.error(f"Failed to get Keycloak admin token: {e}")
            return {"synced": 0, "failed": 0, "skipped": len(pending)}

        synced_count = 0
        failed_count = 0

        for entry in pending:
            try:
                success = await self._sync_entry(entry, admin_token)

                if success:
                    entry.synced = True
                    entry.synced_at = datetime.now(timezone.utc)
                    synced_count += 1

                    # Update user's keycloak_synced flag
                    if entry.operation in (
                        SyncOperation.CREATE_USER.value, SyncOperation.UPDATE_PASSWORD.value
                    ):
                        user_result = await self.session.execute(
                            select(User).where(User.id == entry.user_id)
                        )
                        user = user_result.scalar_one_or_none()
                        if user:
                            user.keycloak_synced = True

                    logger.info(
                        f"Synced {entry.operation} for user {entry.user_id} "
                        f"({entry.username})"
                    )
                else:
                    entry.retry_count += 1
                    entry.last_error = "Keycloak API returned non-success"
                    failed_count += 1

            except (httpx.ConnectError, httpx.TimeoutException) as e:
                # Connectivity/timeout errors — don't count against retries,
                # Keycloak likely went down mid-batch. Stop processing remaining entries.
                entry.last_error = f"Service unavailable: {e}"
                skipped_remaining = len(pending) - synced_count - failed_count
                logger.warning(
                    f"Keycloak became unreachable mid-batch, "
                    f"skipping remaining {skipped_remaining} entries"
                )
                await self.session.commit()
                return {
                    "synced": synced_count,
                    "failed": failed_count,
                    "skipped": skipped_remaining
                }

            except Exception as e:
                entry.retry_count += 1
                entry.last_error = str(e)[:500]
                failed_count += 1
                logger.error(
                    f"Failed to sync {entry.operation} for user {entry.user_id}: {e}"
                )

        await self.session.commit()

        logger.info(
            f"Sync queue processing complete: "
            f"{synced_count} synced, {failed_count} failed"
        )
        return {"synced": synced_count, "failed": failed_count, "skipped": 0}

    async def _sync_entry(self, entry: PasswordSyncQueue, admin_token: str) -> bool:
        """
        Sync a single queue entry to Keycloak.

        Routes to the appropriate Keycloak Admin API call based on operation type.
        """
        if entry.operation == SyncOperation.CREATE_USER.value:
            return await self._create_keycloak_user(entry, admin_token)
        elif entry.operation == SyncOperation.UPDATE_PASSWORD.value:
            return await self._update_keycloak_password(entry, admin_token)
        elif entry.operation == SyncOperation.DELETE_USER.value:
            return await self._delete_keycloak_user(entry, admin_token)
        elif entry.operation in STATE_OPERATIONS:
            # Apply the user's current state, not the one at queue time.
            user = await self._get_user_profile(entry.user_id) if entry.user_id else None
            enabled = await desired_keycloak_enabled(self.session, user)
            entry.operation = (
                SyncOperation.ENABLE_USER if enabled else SyncOperation.DISABLE_USER
            ).value  # record what was applied
            return await self._set_keycloak_enabled(entry, admin_token, enabled)
        else:
            logger.error(f"Unknown sync operation: {entry.operation}")
            return False

    async def _get_user_profile(self, user_id: int) -> Optional[User]:
        """Look up the local User record for profile fields."""
        result = await self.session.execute(
            select(User).where(User.id == user_id)
        )
        return result.scalar_one_or_none()

    async def _update_keycloak_profile(
        self,
        client: httpx.AsyncClient,
        admin_token: str,
        kc_user_id: str,
        user: User,
        username: str,
        enabled: bool,
    ) -> None:
        """Update a Keycloak user's profile fields (email, name) and enabled state."""
        profile_payload = {
            "firstName": user.first_name or "",
            "lastName": user.last_name or "",
            "email": f"{username}@pandas.red",
            "emailVerified": True,
            "enabled": enabled,
        }
        resp = await client.put(
            f"{self.settings.KEYCLOAK_URL}/admin/realms/"
            f"{self.settings.KEYCLOAK_REALM}/users/{kc_user_id}",
            headers={"Authorization": f"Bearer {admin_token}"},
            json=profile_payload
        )
        if resp.status_code != 204:
            logger.warning(
                f"Failed to update Keycloak profile for {username}: "
                f"{resp.status_code} {resp.text}"
            )

    async def _create_keycloak_user(
        self, entry: PasswordSyncQueue, admin_token: str
    ) -> bool:
        """Create a user in Keycloak with credentials and profile."""
        password = decrypt_field(entry.encrypted_password) if entry.encrypted_password else None

        # Look up local user for profile fields
        local_user = await self._get_user_profile(entry.user_id)
        # Created (or updated) in the right state: inactive users and uncleared minors disabled.
        enabled = local_user is not None and await desired_keycloak_enabled(self.session, local_user)

        async with _http_client(timeout=10.0) as client:
            # Check if user already exists
            existing_id = await self._find_keycloak_user(client, admin_token, entry.username)

            if existing_id:
                # User exists — update profile and password
                if local_user:
                    await self._update_keycloak_profile(
                        client, admin_token, existing_id, local_user, entry.username, enabled
                    )
                await self._assign_user_groups(client, admin_token, existing_id)
                if password:
                    return await self._set_keycloak_password(
                        client, admin_token, existing_id, password
                    )
                return True

            # Create new user
            user_payload = {
                "username": entry.username,
                "enabled": enabled,
                "email": f"{entry.username}@pandas.red",
                "emailVerified": True,
                "firstName": (local_user.first_name or "") if local_user else "",
                "lastName": (local_user.last_name or "") if local_user else "",
                "credentials": []
            }

            if password:
                user_payload["credentials"].append({
                    "type": "password",
                    "value": password,
                    "temporary": False
                })

            response = await client.post(
                f"{self.settings.KEYCLOAK_URL}/admin/realms/"
                f"{self.settings.KEYCLOAK_REALM}/users",
                headers={"Authorization": f"Bearer {admin_token}"},
                json=user_payload
            )

            if response.status_code == 201:
                # Add to group if configured
                if self.settings.KEYCLOAK_USER_GROUPS:
                    new_user_id = await self._find_keycloak_user(client, admin_token, entry.username)
                    if new_user_id:
                        await self._assign_user_groups(client, admin_token, new_user_id)
                return True
            elif response.status_code == 409:
                # Conflict — user already exists (race condition), update instead
                logger.info(f"User {entry.username} already exists in Keycloak, updating profile and password")
                kc_user_id = await self._find_keycloak_user(client, admin_token, entry.username)
                if kc_user_id:
                    if local_user:
                        await self._update_keycloak_profile(
                            client, admin_token, kc_user_id, local_user, entry.username, enabled
                        )
                    await self._assign_user_groups(client, admin_token, kc_user_id)
                    if password:
                        return await self._set_keycloak_password(
                            client, admin_token, kc_user_id, password
                        )
                return True
            else:
                logger.error(
                    f"Failed to create Keycloak user {entry.username}: "
                    f"{response.status_code} {response.text}"
                )
                return False

    async def _update_keycloak_password(
        self, entry: PasswordSyncQueue, admin_token: str
    ) -> bool:
        """Update a user's password in Keycloak."""
        password = decrypt_field(entry.encrypted_password) if entry.encrypted_password else None
        if not password:
            logger.error(f"No password to sync for user {entry.username}")
            return False

        async with _http_client(timeout=10.0) as client:
            kc_user_id = await self._find_keycloak_user(client, admin_token, entry.username)

            if not kc_user_id:
                # User doesn't exist yet — create them instead
                logger.info(
                    f"User {entry.username} not found in Keycloak, creating instead"
                )
                entry.operation = SyncOperation.CREATE_USER.value
                return await self._create_keycloak_user(entry, admin_token)

            return await self._set_keycloak_password(
                client, admin_token, kc_user_id, password
            )

    async def _delete_keycloak_user(
        self, entry: PasswordSyncQueue, admin_token: str
    ) -> bool:
        """Delete a user from Keycloak."""
        async with _http_client(timeout=10.0) as client:
            kc_user_id = await self._find_keycloak_user(client, admin_token, entry.username)

            if not kc_user_id:
                # User doesn't exist — nothing to delete
                logger.info(f"User {entry.username} not found in Keycloak, nothing to delete")
                return True

            response = await client.delete(
                f"{self.settings.KEYCLOAK_URL}/admin/realms/"
                f"{self.settings.KEYCLOAK_REALM}/users/{kc_user_id}",
                headers={"Authorization": f"Bearer {admin_token}"}
            )

            if response.status_code == 204:
                return True
            else:
                logger.error(
                    f"Failed to delete Keycloak user {entry.username}: "
                    f"{response.status_code} {response.text}"
                )
                return False

    async def _set_keycloak_enabled(
        self, entry: PasswordSyncQueue, admin_token: str, enabled: bool
    ) -> bool:
        """Enable or disable a Keycloak user (account kept, sign-in blocked when disabled)."""
        async with _http_client(timeout=10.0) as client:
            kc_user_id = await self._find_keycloak_user(client, admin_token, entry.username)
            if not kc_user_id:
                logger.info(f"User {entry.username} not found in Keycloak, nothing to "
                            f"{'enable' if enabled else 'disable'}")
                return True
            response = await client.put(
                f"{self.settings.KEYCLOAK_URL}/admin/realms/"
                f"{self.settings.KEYCLOAK_REALM}/users/{kc_user_id}",
                headers={"Authorization": f"Bearer {admin_token}"},
                json={"enabled": enabled},
            )
            if response.status_code == 204:
                return True
            logger.error(
                f"Failed to set enabled={enabled} for Keycloak user {entry.username}: "
                f"{response.status_code} {response.text}"
            )
            return False

    async def _find_keycloak_group(
        self,
        client: httpx.AsyncClient,
        admin_token: str,
        group_name: str
    ) -> Optional[str]:
        """Find a Keycloak group ID by name. Returns None if not found."""
        response = await client.get(
            f"{self.settings.KEYCLOAK_URL}/admin/realms/"
            f"{self.settings.KEYCLOAK_REALM}/groups",
            headers={"Authorization": f"Bearer {admin_token}"},
            params={"search": group_name, "exact": "true"}
        )

        if response.status_code != 200:
            logger.error(f"Failed to search Keycloak groups: {response.status_code}")
            return None

        groups = response.json()
        for group in groups:
            if group.get("name") == group_name:
                return group["id"]
        return None

    async def _add_user_to_group(
        self,
        client: httpx.AsyncClient,
        admin_token: str,
        kc_user_id: str,
        group_name: str
    ) -> bool:
        """Add a Keycloak user to a group by name. Idempotent."""
        group_id = await self._find_keycloak_group(client, admin_token, group_name)
        if not group_id:
            logger.warning(f"Keycloak group '{group_name}' not found, skipping group assignment")
            return False

        response = await client.put(
            f"{self.settings.KEYCLOAK_URL}/admin/realms/"
            f"{self.settings.KEYCLOAK_REALM}/users/{kc_user_id}/groups/{group_id}",
            headers={"Authorization": f"Bearer {admin_token}"}
        )

        if response.status_code == 204:
            logger.info(f"Added user {kc_user_id} to group '{group_name}'")
            return True
        else:
            logger.warning(
                f"Failed to add user {kc_user_id} to group '{group_name}': "
                f"{response.status_code} {response.text}"
            )
            return False

    async def _assign_user_groups(
        self,
        client: httpx.AsyncClient,
        admin_token: str,
        kc_user_id: str
    ) -> None:
        """Assign a Keycloak user to all configured groups."""
        if not self.settings.KEYCLOAK_USER_GROUPS:
            return
        for group_name in self.settings.KEYCLOAK_USER_GROUPS.split(","):
            group_name = group_name.strip()
            if group_name:
                await self._add_user_to_group(client, admin_token, kc_user_id, group_name)

    async def _set_keycloak_password(
        self,
        client: httpx.AsyncClient,
        admin_token: str,
        kc_user_id: str,
        password: str
    ) -> bool:
        """Set a user's password in Keycloak."""
        response = await client.put(
            f"{self.settings.KEYCLOAK_URL}/admin/realms/"
            f"{self.settings.KEYCLOAK_REALM}/users/{kc_user_id}/reset-password",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={
                "type": "password",
                "value": password,
                "temporary": False
            }
        )

        if response.status_code == 204:
            return True
        else:
            logger.error(
                f"Failed to set password for Keycloak user {kc_user_id}: "
                f"{response.status_code} {response.text}"
            )
            return False

    async def _get_admin_token(self) -> str:
        """Get Keycloak admin access token via client credentials grant."""
        async with _http_client(timeout=10.0) as client:
            response = await client.post(
                f"{self.settings.KEYCLOAK_URL}/realms/"
                f"{self.settings.KEYCLOAK_REALM}/protocol/openid-connect/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.settings.KEYCLOAK_ADMIN_CLIENT_ID,
                    "client_secret": self.settings.KEYCLOAK_ADMIN_CLIENT_SECRET
                }
            )

            if response.status_code != 200:
                raise RuntimeError(
                    f"Failed to get admin token: {response.status_code} {response.text}"
                )

            data = response.json()
            return data["access_token"]

    async def _find_keycloak_user(
        self,
        client: httpx.AsyncClient,
        admin_token: str,
        username: str
    ) -> Optional[str]:
        """Find a Keycloak user ID by username. Returns None if not found."""
        response = await client.get(
            f"{self.settings.KEYCLOAK_URL}/admin/realms/"
            f"{self.settings.KEYCLOAK_REALM}/users",
            headers={"Authorization": f"Bearer {admin_token}"},
            params={"username": username, "exact": "true"}
        )

        if response.status_code != 200:
            logger.error(f"Failed to search Keycloak users: {response.status_code}")
            return None

        users = response.json()
        if not users:
            return None

        return users[0]["id"]

    async def ensure_webhook(self) -> dict:
        """Check if a Keycloak webhook exists pointing at this app; create one if not.

        Uses the p2-inc/keycloak-events plugin REST API:
          GET  /realms/{realm}/webhooks  — list existing webhooks
          POST /realms/{realm}/webhooks  — create a new webhook

        Returns:
            Dict with 'status' ('exists', 'created', 'error') and optional details.
        """
        if not self.settings.KEYCLOAK_URL:
            return {"status": "error", "detail": "Keycloak URL not configured"}

        webhook_secret = self.settings.KEYCLOAK_WEBHOOK_SECRET
        if not webhook_secret:
            return {"status": "error", "detail": "KEYCLOAK_WEBHOOK_SECRET not configured"}

        # Build the target URL that Keycloak should POST events to
        target_url = f"{self.settings.FRONTEND_URL}/api/webhooks/keycloak"
        realm = self.settings.KEYCLOAK_REALM
        webhooks_url = (
            f"{self.settings.KEYCLOAK_URL}/realms/{realm}/webhooks"
        )

        try:
            admin_token = await self._get_admin_token()
        except Exception as e:
            return {"status": "error", "detail": f"Failed to get admin token: {e}"}

        headers = {"Authorization": f"Bearer {admin_token}"}

        try:
            async with _http_client(timeout=10.0) as client:
                # List existing webhooks
                resp = await client.get(webhooks_url, headers=headers)

                if resp.status_code == 404:
                    return {
                        "status": "error",
                        "detail": (
                            "Webhook endpoint not found — is the p2-inc/keycloak-events "
                            "plugin installed in Keycloak?"
                        ),
                    }

                if resp.status_code != 200:
                    return {
                        "status": "error",
                        "detail": f"Failed to list webhooks: {resp.status_code} {resp.text}",
                    }

                webhooks = resp.json()

                # Check if one already points to our target URL
                for wh in webhooks:
                    if wh.get("url") == target_url:
                        wh_id = wh.get("id", "")
                        enabled = wh.get("enabled", False)
                        logger.info(
                            f"Keycloak webhook already exists (id={wh_id}, enabled={enabled})"
                        )
                        return {
                            "status": "exists",
                            "webhook_id": wh_id,
                            "enabled": enabled,
                            "url": target_url,
                        }

                # Create a new webhook
                payload = {
                    "enabled": True,
                    "url": target_url,
                    "secret": webhook_secret,
                    "eventTypes": ["*"],
                }
                create_resp = await client.post(
                    webhooks_url, headers=headers, json=payload
                )

                if create_resp.status_code in (200, 201):
                    created = create_resp.json() if create_resp.text else {}
                    wh_id = created.get("id", "")
                    logger.info(f"Created Keycloak webhook (id={wh_id}) → {target_url}")
                    return {
                        "status": "created",
                        "webhook_id": wh_id,
                        "url": target_url,
                    }
                else:
                    return {
                        "status": "error",
                        "detail": f"Failed to create webhook: {create_resp.status_code} {create_resp.text}",
                    }

        except (httpx.ConnectError, httpx.TimeoutException) as e:
            return {"status": "error", "detail": f"Keycloak unreachable: {e}"}
        except Exception as e:
            logger.error(f"Webhook setup error: {e}")
            return {"status": "error", "detail": str(e)}

    async def check_keycloak_health(self) -> bool:
        """Check if Keycloak is reachable."""
        if not self.settings.KEYCLOAK_URL:
            return False

        try:
            async with _http_client(timeout=5.0) as client:
                response = await client.get(
                    f"{self.settings.KEYCLOAK_URL}/realms/"
                    f"{self.settings.KEYCLOAK_REALM}"
                )
                return response.status_code == 200
        except (httpx.ConnectError, httpx.TimeoutException):
            return False

    async def get_queue_stats(self) -> dict:
        """Get sync queue statistics for admin dashboard."""
        max_retries = self.settings.PASSWORD_SYNC_MAX_RETRIES

        result = await self.session.execute(
            select(
                func.count(PasswordSyncQueue.id).label('total'),
                func.sum(
                    case((PasswordSyncQueue.synced == True, 1), else_=0)
                ).label('synced'),
                func.sum(
                    case(
                        (
                            (PasswordSyncQueue.synced == False) &
                            (PasswordSyncQueue.retry_count < max_retries),
                            1
                        ),
                        else_=0
                    )
                ).label('pending'),
                func.sum(
                    case(
                        (
                            (PasswordSyncQueue.synced == False) &
                            (PasswordSyncQueue.retry_count >= max_retries),
                            1
                        ),
                        else_=0
                    )
                ).label('failed'),
            )
        )
        stats = result.first()

        # Get failed entries for detail
        failed_result = await self.session.execute(
            select(PasswordSyncQueue).where(
                PasswordSyncQueue.synced == False,
                PasswordSyncQueue.retry_count >= max_retries
            ).order_by(PasswordSyncQueue.created_at.desc())
        )
        failed_entries = failed_result.scalars().all()

        return {
            "total": stats.total or 0,
            "synced": stats.synced or 0,
            "pending": stats.pending or 0,
            "failed": stats.failed or 0,
            "failed_entries": [
                {
                    "id": e.id,
                    "user_id": e.user_id,
                    "username": e.username,
                    "operation": e.operation,
                    "retry_count": e.retry_count,
                    "last_error": e.last_error,
                    "created_at": e.created_at.isoformat() if e.created_at else None
                }
                for e in failed_entries
            ]
        }
