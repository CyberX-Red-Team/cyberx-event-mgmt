"""VPN service for managing VPN credentials."""
import logging
import re
import zipfile
import io
import hashlib
from datetime import datetime, timezone
from typing import Optional, List, Tuple
from sqlalchemy import select, func, or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User
from app.models.vpn import VPNCredential
from app.config import get_settings
from app.utils.r2_client import R2Client

logger = logging.getLogger(__name__)

settings = get_settings()


def parse_wireguard_config(
    config_content: str,
    endpoint_override: Optional[str] = None,
) -> dict:
    """
    Parse a WireGuard configuration file into a flat dictionary of fields.

    This is a pure function with no side effects so it can be reused by both
    the synchronous import path and the background import service.

    Args:
        config_content: Raw text content of the config file
        endpoint_override: Optional endpoint to use instead of the parsed value

    Returns:
        Dict with the parsed fields. Keys: ``private_key``, ``preshared_key``,
        ``addresses`` (list), ``endpoint``, ``mtu``, ``dns``, ``public_key``,
        ``allowed_ips``, ``persistent_keepalive``, ``table``, ``save_config``,
        ``fwmark``.

    Raises:
        ValueError: If required fields (PrivateKey, Address, Endpoint) are missing.
    """
    private_key = None
    addresses: list[str] = []
    parsed_endpoint = None
    preshared_key = None
    mtu = None
    dns = None
    public_key = None
    allowed_ips = None
    persistent_keepalive = None
    table = None
    save_config = None
    fwmark = None

    for line in config_content.split("\n"):
        line = line.strip()
        if line.startswith("PrivateKey"):
            match = re.match(r"PrivateKey\s*=\s*(.+)", line)
            if match:
                private_key = match.group(1).strip()
        elif line.startswith("PresharedKey"):
            match = re.match(r"PresharedKey\s*=\s*(.+)", line)
            if match:
                preshared_key = match.group(1).strip()
        elif line.startswith("Address"):
            match = re.match(r"Address\s*=\s*(.+)", line)
            if match:
                addr_str = match.group(1).strip()
                addresses = [a.strip() for a in addr_str.split(",")]
        elif line.startswith("Endpoint"):
            match = re.match(r"Endpoint\s*=\s*(.+)", line)
            if match:
                parsed_endpoint = match.group(1).strip()
        elif line.startswith("MTU"):
            match = re.match(r"MTU\s*=\s*(.+)", line)
            if match:
                mtu = match.group(1).strip()
        elif line.startswith("DNS"):
            match = re.match(r"DNS\s*=\s*(.+)", line)
            if match:
                dns = match.group(1).strip()
        elif line.startswith("#") and "DNS" in line:
            match = re.match(r"#\s*DNS\s*=\s*(.+)", line)
            if match:
                dns = match.group(1).strip()
        elif line.startswith("PublicKey"):
            match = re.match(r"PublicKey\s*=\s*(.+)", line)
            if match:
                public_key = match.group(1).strip()
        elif line.startswith("AllowedIPs"):
            match = re.match(r"AllowedIPs\s*=\s*(.+)", line)
            if match:
                allowed_ips = match.group(1).strip()
        elif line.startswith("PersistentKeepalive"):
            match = re.match(r"PersistentKeepalive\s*=\s*(.+)", line)
            if match:
                persistent_keepalive = match.group(1).strip()
        elif line.startswith("Table"):
            match = re.match(r"Table\s*=\s*(.+)", line)
            if match:
                table = match.group(1).strip()
        elif line.startswith("SaveConfig"):
            match = re.match(r"SaveConfig\s*=\s*(.+)", line)
            if match:
                save_config = match.group(1).strip()
        elif line.startswith("FwMark"):
            match = re.match(r"FwMark\s*=\s*(.+)", line)
            if match:
                fwmark = match.group(1).strip()

    final_endpoint = endpoint_override or parsed_endpoint

    missing = []
    if not private_key:
        missing.append("PrivateKey")
    if not addresses:
        missing.append("Address")
    if not final_endpoint:
        missing.append("Endpoint")
    if missing:
        raise ValueError(
            f"Invalid WireGuard config - missing required fields: {', '.join(missing)}"
        )

    return {
        "private_key": private_key,
        "preshared_key": preshared_key,
        "addresses": addresses,
        "endpoint": final_endpoint,
        "mtu": mtu,
        "dns": dns,
        "public_key": public_key,
        "allowed_ips": allowed_ips,
        "persistent_keepalive": persistent_keepalive,
        "table": table,
        "save_config": save_config,
        "fwmark": fwmark,
    }


def split_addresses(addresses: list[str]) -> tuple[str, Optional[str], Optional[str], Optional[str]]:
    """
    Split a list of WireGuard interface addresses into the per-family columns.

    Returns ``(interface_ip, ipv4_address, ipv6_local, ipv6_global)``.
    """
    interface_ip = ",".join(addresses)
    ipv4_address: Optional[str] = None
    ipv6_local: Optional[str] = None
    ipv6_global: Optional[str] = None

    for addr in addresses:
        ip = addr.split("/")[0]
        if "." in ip:  # IPv4
            ipv4_address = ip
        elif ip.startswith("fd00:") or ip.startswith("fe80:"):
            ipv6_local = ip
        elif ":" in ip:
            ipv6_global = ip

    return interface_ip, ipv4_address, ipv6_local, ipv6_global


class VPNEventError(ValueError):
    """An event-pool precondition failed (#46). ``status_code`` maps it to HTTP."""

    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.status_code = status_code


def _event_pool(event_id: Optional[int]):
    """
    WHERE clause for one event's pool (#46).

    ``VPNCredential.event_id == None`` would compile to ``IS NULL`` and hand
    out unscoped rows, so a missing event matches nothing instead. Unscoped
    (NULL) rows are never assigned.
    """
    if event_id is None:
        return VPNCredential.id.is_(None)  # matches no row
    return VPNCredential.event_id == event_id


class VPNService:
    """Service for managing VPN credentials."""

    def __init__(self, session: AsyncSession):
        """Initialize VPN service."""
        self.session = session
        self._r2: Optional[R2Client] = None

    # ─── R2 helpers ──────────────────────────────────────────────────

    @property
    def r2(self) -> R2Client:
        """Lazy-initialized shared R2 client."""
        if self._r2 is None:
            self._r2 = R2Client.from_settings()
        return self._r2

    def _upload_to_r2(self, key: str, data: bytes) -> bool:
        """Upload raw VPN config to R2 (synchronous)."""
        ok = self.r2.put_object(key, data, content_type="text/plain")
        if ok:
            logger.info("Uploaded VPN config to R2: %s", key)
        return ok

    def _download_from_r2(self, key: str) -> Optional[bytes]:
        """Download raw VPN config from R2 (synchronous)."""
        return self.r2.get_object(key)

    def _delete_from_r2(self, key: str) -> bool:
        """Delete a VPN config from R2 (synchronous)."""
        return self.r2.delete_object(key)

    @staticmethod
    def _make_r2_key(credential_id: int) -> str:
        return f"vpn-configs/{credential_id}.conf"

    async def get_raw_config(self, vpn: VPNCredential) -> str:
        """Get raw config content from R2, falling back to generated config."""
        if vpn.r2_key:
            data = self._download_from_r2(vpn.r2_key)
            if data:
                return data.decode('utf-8')
            logger.warning("R2 download failed for VPN %d, falling back to generation", vpn.id)
        return await self.generate_wireguard_config(vpn)

    async def get_credential(self, vpn_id: int) -> Optional[VPNCredential]:
        """Get a VPN credential by ID."""
        result = await self.session.execute(
            select(VPNCredential).where(VPNCredential.id == vpn_id)
        )
        return result.scalar_one_or_none()

    async def get_user_credentials(self, user_id: int) -> List[VPNCredential]:
        """Get all VPN credentials assigned to a user."""
        result = await self.session.execute(
            select(VPNCredential)
            .where(VPNCredential.assigned_to_user_id == user_id)
            .order_by(VPNCredential.assigned_at.desc())
        )
        return list(result.scalars().all())

    async def get_user_credential(self, user_id: int) -> Optional[VPNCredential]:
        """Get first VPN credential assigned to a user (for backwards compatibility)."""
        credentials = await self.get_user_credentials(user_id)
        return credentials[0] if credentials else None

    async def get_user_vpn_count(self, user_id: int) -> int:
        """Get count of VPN credentials assigned to a user."""
        result = await self.session.execute(
            select(func.count(VPNCredential.id))
            .where(VPNCredential.assigned_to_user_id == user_id)
        )
        return result.scalar() or 0

    _SORTABLE_VPN_COLUMNS = {
        "id", "ipv4_address", "endpoint", "assignment_type",
        "is_available", "assigned_at", "assigned_to_user_id", "created_at",
        "event_id",
    }

    _GROUPABLE_VPN_COLUMNS = {
        "assignment_type", "endpoint", "is_available", "assigned_to_user_id",
        "event_id",
    }

    async def list_credentials(
        self,
        page: int = 1,
        page_size: int = 50,
        is_available: Optional[bool] = None,
        assignment_type: Optional[str] = None,
        assigned_to_user_id: Optional[int] = None,
        search: Optional[str] = None,
        sort_by: str = "id",
        sort_order: str = "asc",
        group_by: Optional[str] = None,
        event_id: Optional[int] = None,
        unscoped: bool = False,
    ) -> Tuple[List[VPNCredential], int]:
        """List VPN credentials with filtering and pagination.

        ``event_id`` limits the list to one event's pool; ``unscoped=True``
        to rows with no event (takes precedence over ``event_id``).
        """
        query = select(VPNCredential)
        count_query = select(func.count(VPNCredential.id))

        # Apply filters
        if unscoped:
            query = query.where(VPNCredential.event_id.is_(None))
            count_query = count_query.where(VPNCredential.event_id.is_(None))
        elif event_id is not None:
            query = query.where(VPNCredential.event_id == event_id)
            count_query = count_query.where(VPNCredential.event_id == event_id)

        if is_available is not None:
            query = query.where(VPNCredential.is_available == is_available)
            count_query = count_query.where(VPNCredential.is_available == is_available)

        if assignment_type is not None:
            query = query.where(VPNCredential.assignment_type == assignment_type)
            count_query = count_query.where(VPNCredential.assignment_type == assignment_type)

        if assigned_to_user_id is not None:
            query = query.where(VPNCredential.assigned_to_user_id == assigned_to_user_id)
            count_query = count_query.where(VPNCredential.assigned_to_user_id == assigned_to_user_id)

        if search:
            search_filter = or_(
                VPNCredential.ipv4_address.ilike(f"%{search}%"),
                VPNCredential.assigned_to_username.ilike(f"%{search}%")
            )
            query = query.where(search_filter)
            count_query = count_query.where(search_filter)

        # Get total count
        total_result = await self.session.execute(count_query)
        total = total_result.scalar()

        # Apply sorting and pagination
        if sort_by not in self._SORTABLE_VPN_COLUMNS:
            sort_by = "id"
        sort_column = getattr(VPNCredential, sort_by, VPNCredential.id)

        # When grouping, use group column as primary sort so same-group
        # rows are contiguous; sort_column is a tiebreaker within groups.
        if group_by and group_by in self._GROUPABLE_VPN_COLUMNS:
            if group_by == "assigned_to_user_id":
                # Special handling: group users, then instances, then unassigned.
                # Include snapshot fields (assigned_to_name) so rows where the
                # user FK was SET NULL on deletion still group with users
                # (matches frontend grouping which checks assigned_to_name).
                from sqlalchemy import case, literal
                group_order = case(
                    (or_(
                        VPNCredential.assigned_to_user_id.isnot(None),
                        VPNCredential.assigned_to_name.isnot(None),
                    ), literal(1)),
                    (VPNCredential.assigned_to_instance_id.isnot(None), literal(2)),
                    else_=literal(3),
                )
                query = query.order_by(
                    group_order,
                    VPNCredential.assigned_to_name.asc().nullslast(),
                    VPNCredential.assigned_to_user_id.asc().nullslast(),
                    VPNCredential.assigned_to_instance_id.asc().nullslast(),
                    sort_column.asc(),
                )
            else:
                group_col = getattr(VPNCredential, group_by)
                query = query.order_by(group_col.asc().nullslast(), sort_column.asc())
        elif sort_order == "desc":
            query = query.order_by(sort_column.desc())
        else:
            query = query.order_by(sort_column.asc())
        # Skip pagination when grouping (return all rows for accurate groups)
        if not (group_by and group_by in self._GROUPABLE_VPN_COLUMNS):
            offset = (page - 1) * page_size
            query = query.offset(offset).limit(page_size)

        result = await self.session.execute(query)
        credentials = result.scalars().all()

        return list(credentials), total

    async def assign_vpn(
        self,
        user_id: int,
        username: Optional[str] = None,
        *,
        event_id: Optional[int],
    ) -> Tuple[bool, str, Optional[VPNCredential]]:
        """
        Assign an available VPN credential from ``event_id``'s pool to a user.

        Uses SELECT FOR UPDATE with skip_locked to prevent race conditions
        when multiple requests try to assign the same VPN credential.

        Returns:
            Tuple of (success, message, vpn_credential)
        """
        # Find available credential with row-level lock
        # skip_locked=True: Skip rows locked by other transactions (prevents deadlocks)
        result = await self.session.execute(
            select(VPNCredential)
            .where(
                _event_pool(event_id),
                VPNCredential.is_available == True,
                VPNCredential.assignment_type == "USER_REQUESTABLE"  # Only user-requestable VPNs
            )
            .order_by(func.random())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        vpn = result.scalar_one_or_none()

        if not vpn:
            return False, "No available VPN credentials", None

        # Assign to user (row is now locked until commit)
        vpn.assigned_to_user_id = user_id
        vpn.assigned_to_username = username
        vpn.assigned_at = datetime.now(timezone.utc)
        vpn.is_available = False

        # Snapshot user identity (survives user deletion)
        user_result = await self.session.execute(select(User).where(User.id == user_id))
        user = user_result.scalar_one_or_none()
        if user:
            vpn.assigned_to_email = user.email
            vpn.assigned_to_name = f"{user.first_name or ''} {user.last_name or ''}".strip() or None

        await self.session.commit()
        await self.session.refresh(vpn)

        return True, "VPN assigned successfully", vpn

    async def request_vpns(
        self,
        user_id: int,
        count: int,
        username: Optional[str] = None,
        *,
        event_id: Optional[int],
    ) -> Tuple[int, str, List[VPNCredential]]:
        """
        Request multiple VPN credentials for a user (participant self-service).

        Only rows in ``event_id``'s pool are assigned (#46).

        Uses SELECT FOR UPDATE with skip_locked to prevent race conditions
        when multiple concurrent requests try to assign VPN credentials.

        Args:
            user_id: User requesting the VPNs
            count: Number of VPNs requested (max 25)
            username: Optional username to record in assignment
            event_id: Event whose pool to draw from (required keyword)

        Returns:
            Tuple of (assigned_count, message, list of assigned VPNs)
        """
        # Enforce max 25 per request
        if count > 25:
            count = 25

        if count < 1:
            return 0, "Count must be at least 1", []

        # Find available credentials with row-level lock
        # skip_locked=True: Skip rows locked by other transactions
        # This prevents race conditions during concurrent bulk assignments
        result = await self.session.execute(
            select(VPNCredential)
            .where(
                _event_pool(event_id),
                VPNCredential.is_available == True,
                VPNCredential.assignment_type == "USER_REQUESTABLE"  # Only user-requestable VPNs
            )
            .order_by(func.random())
            .limit(count)
            .with_for_update(skip_locked=True)
        )
        available_vpns = list(result.scalars().all())

        if not available_vpns:
            return 0, "No available VPN credentials", []

        # Generate unique batch ID for this request
        import uuid
        batch_id = str(uuid.uuid4())

        assigned_vpns = []
        now = datetime.now(timezone.utc)

        # Snapshot user identity (survives user deletion)
        user_result = await self.session.execute(select(User).where(User.id == user_id))
        user = user_result.scalar_one_or_none()
        snapshot_email = user.email if user else None
        snapshot_name = (f"{user.first_name or ''} {user.last_name or ''}".strip() or None) if user else None

        # Update all VPNs (rows are now locked until commit)
        for vpn in available_vpns:
            vpn.assigned_to_user_id = user_id
            vpn.assigned_to_username = username
            vpn.assigned_to_email = snapshot_email
            vpn.assigned_to_name = snapshot_name
            vpn.assigned_at = now
            vpn.request_batch_id = batch_id
            vpn.is_available = False
            assigned_vpns.append(vpn)

        await self.session.commit()

        if len(assigned_vpns) < count:
            return len(assigned_vpns), f"Assigned {len(assigned_vpns)} VPNs (only {len(assigned_vpns)} available)", assigned_vpns

        return len(assigned_vpns), f"Assigned {len(assigned_vpns)} VPN credentials", assigned_vpns

    async def get_available_count(self, *, event_id: Optional[int]) -> int:
        """Get count of available user-requestable VPNs in ``event_id``'s pool."""
        result = await self.session.execute(
            select(func.count(VPNCredential.id))
            .where(
                _event_pool(event_id),
                VPNCredential.is_available == True,
                VPNCredential.assignment_type == 'USER_REQUESTABLE'
            )
        )
        return result.scalar() or 0

    async def bulk_assign(
        self,
        user_ids: List[int],
        usernames: Optional[dict] = None,
        *,
        event_id: Optional[int],
    ) -> Tuple[int, List[int], List[str]]:
        """
        Bulk assign VPN credentials to multiple users (one VPN per user).

        Args:
            user_ids: List of user IDs to assign VPNs to
            usernames: Optional dict mapping user_id to username

        Returns:
            Tuple of (success_count, failed_ids, error_messages)
        """
        success_count = 0
        failed_ids = []
        errors = []
        usernames = usernames or {}

        for user_id in user_ids:
            username = usernames.get(user_id)
            success, message, _ = await self.assign_vpn(user_id, username, event_id=event_id)
            if success:
                success_count += 1
            else:
                failed_ids.append(user_id)
                errors.append(f"User {user_id}: {message}")

        return success_count, failed_ids, errors

    async def get_unscoped_count(self) -> int:
        """Count credentials with no event (never assigned; #46)."""
        result = await self.session.execute(
            select(func.count(VPNCredential.id)).where(VPNCredential.event_id.is_(None))
        )
        return result.scalar() or 0

    async def get_statistics(self, event_id: Optional[int] = None) -> dict:
        """Get VPN statistics, for one event's pool when ``event_id`` is given.

        ``unscoped_count`` (rows with no event) is always global.
        """
        total_q = select(func.count(VPNCredential.id))
        available_q = select(func.count(VPNCredential.id)).where(VPNCredential.is_available == True)
        if event_id is not None:
            total_q = total_q.where(VPNCredential.event_id == event_id)
            available_q = available_q.where(VPNCredential.event_id == event_id)

        total = (await self.session.execute(total_q)).scalar() or 0
        available = (await self.session.execute(available_q)).scalar() or 0

        return {
            "total_credentials": total,
            "available_count": available,
            "assigned_count": total - available,
            "unscoped_count": await self.get_unscoped_count(),
        }

    async def attribute_unscoped(
        self,
        event_id: int,
        *,
        vpn_ids: Optional[List[int]] = None,
        expected_count: Optional[int] = None,
    ) -> List[int]:
        """
        Attribute unscoped credentials (``event_id IS NULL``) to an event (#46).

        With ``vpn_ids``, exactly those rows, which must all exist and be
        unscoped. Without them, every unscoped row, and ``expected_count``
        must equal the current unscoped count so nobody attributes rows they
        didn't see. The event must exist and not be archived.

        Does not commit. Returns the attributed ids.

        Raises:
            VPNEventError: precondition failed (``status_code`` 400/404/409)
        """
        from app.models.event import Event

        event = (
            await self.session.execute(select(Event).where(Event.id == event_id))
        ).scalar_one_or_none()
        if event is None:
            raise VPNEventError("Event not found", status_code=404)
        if event.is_archived:
            raise VPNEventError(
                "Event is archived; delete these credentials instead", status_code=409
            )

        if vpn_ids is not None:
            ids = sorted(set(vpn_ids))
            if not ids:
                raise VPNEventError("vpn_ids is empty", status_code=400)
            rows = (
                await self.session.execute(
                    select(VPNCredential.id, VPNCredential.event_id)
                    .where(VPNCredential.id.in_(ids))
                    .with_for_update()
                )
            ).all()
            found = {r[0]: r[1] for r in rows}
            missing = [i for i in ids if i not in found]
            if missing:
                raise VPNEventError(f"VPN credentials not found: {missing[:20]}", status_code=409)
            scoped = [i for i in ids if found[i] is not None]
            if scoped:
                raise VPNEventError(
                    f"VPN credentials already belong to an event: {scoped[:20]}",
                    status_code=409,
                )
        else:
            if expected_count is None:
                raise VPNEventError(
                    "expected_count is required when vpn_ids is not given", status_code=400
                )
            ids = [
                r[0]
                for r in (
                    await self.session.execute(
                        select(VPNCredential.id)
                        .where(VPNCredential.event_id.is_(None))
                        .order_by(VPNCredential.id)
                        .with_for_update()
                    )
                ).all()
            ]
            if len(ids) != expected_count:
                raise VPNEventError(
                    f"Unscoped count is {len(ids)}, not {expected_count}; reload and try again",
                    status_code=409,
                )
            if not ids:
                return []

        await self.session.execute(
            update(VPNCredential)
            .where(VPNCredential.id.in_(ids), VPNCredential.event_id.is_(None))
            .values(event_id=event_id)
            .execution_options(synchronize_session=False)
        )
        return ids

    # ─── Instance VPN Assignment Methods ────────────────────────────────────

    async def assign_vpn_to_instance(
        self,
        instance_id: int,
        *,
        event_id: Optional[int],
    ) -> Tuple[bool, str, Optional[VPNCredential]]:
        """
        Assign an available INSTANCE_AUTO_ASSIGN VPN from ``event_id``'s pool
        to an instance.

        Uses SELECT FOR UPDATE with skip_locked to prevent race conditions
        when multiple instances are being created concurrently.

        Args:
            instance_id: Instance ID to assign VPN to (0 = reserve only)
            event_id: Event whose pool to draw from (required keyword)

        Returns:
            Tuple of (success, message, vpn_credential)
        """
        import logging
        logger = logging.getLogger(__name__)

        # Find available INSTANCE_AUTO_ASSIGN credential with row-level lock
        result = await self.session.execute(
            select(VPNCredential)
            .where(
                _event_pool(event_id),
                VPNCredential.is_available == True,
                VPNCredential.assignment_type == "INSTANCE_AUTO_ASSIGN"
            )
            .order_by(func.random())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        vpn = result.scalar_one_or_none()

        if not vpn:
            logger.warning("No available INSTANCE_AUTO_ASSIGN VPN credentials for instance %d", instance_id)
            return False, "No available INSTANCE_AUTO_ASSIGN VPN credentials", None

        # Assign to instance (row is now locked until commit)
        # Only set instance_id if it's a real ID (> 0)
        # For placeholder (0), we reserve the VPN without setting FK
        if instance_id > 0:
            vpn.assigned_to_instance_id = instance_id
        vpn.assigned_instance_at = datetime.now(timezone.utc)
        vpn.is_available = False

        await self.session.commit()
        await self.session.refresh(vpn)

        if instance_id > 0:
            logger.info("Assigned VPN %d to instance %d", vpn.id, instance_id)
        else:
            logger.info("Reserved VPN %d for instance (ID pending)", vpn.id)
        return True, "VPN assigned to instance successfully", vpn

    async def release_instance_reservation(self, vpn_id: int) -> None:
        """
        Return a VPN reserved for an instance that was never created (#46).

        Rolls back first (the failed step may have poisoned the transaction),
        then makes the row available again, but only while it is still unlinked
        (no instance, no user). Its ``event_id`` is unchanged, so it goes back
        to the same event's pool. Commits.

        Safe because the config is only handed out through cloud-init, which
        finds it via a saved instance's ``vpn_config_token``.
        """
        await self.session.rollback()
        await self.session.execute(
            update(VPNCredential)
            .where(
                VPNCredential.id == vpn_id,
                VPNCredential.assigned_to_instance_id.is_(None),
                VPNCredential.assigned_to_user_id.is_(None),
            )
            .values(is_available=True, assigned_instance_at=None)
            .execution_options(synchronize_session=False)
        )
        await self.session.commit()
        logger.info("Released VPN %d reserved for a failed instance creation", vpn_id)

    async def get_instance_vpn(self, instance_id: int) -> Optional[VPNCredential]:
        """
        Get the VPN credential an instance is using now.

        An agent VPN cycle burns the old credential but keeps its instance
        link for the audit trail, so an instance can have several linked rows.
        The current one is the most recently linked: order by
        assigned_instance_at (set on every instance link; assigned_at is the
        participant timestamp and is never set here), newest first with NULLs
        last on every database, then by id.

        Args:
            instance_id: Instance ID to look up

        Returns:
            VPNCredential if found, None otherwise
        """
        result = await self.session.execute(
            select(VPNCredential)
            .where(
                VPNCredential.assigned_to_instance_id == instance_id,
            )
            .order_by(
                VPNCredential.assigned_instance_at.desc().nulls_last(),
                VPNCredential.id.desc(),
            )
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_available_instance_vpn_count(self, *, event_id: Optional[int]) -> int:
        """
        Get count of available INSTANCE_AUTO_ASSIGN VPN credentials in
        ``event_id``'s pool.

        Returns:
            Number of available instance VPN credentials
        """
        result = await self.session.execute(
            select(func.count(VPNCredential.id))
            .where(
                _event_pool(event_id),
                VPNCredential.is_available == True,
                VPNCredential.assignment_type == "INSTANCE_AUTO_ASSIGN"
            )
        )
        return result.scalar() or 0

    async def update_assignment_type(
        self,
        vpn_id: int,
        assignment_type: str
    ) -> Tuple[bool, str]:
        """
        Update VPN assignment type.

        Can only change if VPN is not currently assigned to a user or instance.

        Args:
            vpn_id: VPN credential ID
            assignment_type: New type (USER_REQUESTABLE | INSTANCE_AUTO_ASSIGN | RESERVED)

        Returns:
            Tuple of (success, message)
        """
        # Validate assignment type
        valid_types = ["USER_REQUESTABLE", "INSTANCE_AUTO_ASSIGN", "RESERVED"]
        if assignment_type not in valid_types:
            return False, f"Invalid assignment type. Must be one of: {', '.join(valid_types)}"

        # Get the VPN credential
        vpn = await self.get_credential(vpn_id)
        if not vpn:
            return False, "VPN credential not found"

        # Check if VPN is currently assigned
        if not vpn.is_available:
            return False, "Cannot change assignment type while VPN is assigned to a user or instance"

        # Update assignment type
        vpn.assignment_type = assignment_type
        await self.session.commit()

        return True, f"Assignment type updated to {assignment_type}"

    async def bulk_update_assignment_type(
        self,
        vpn_ids: List[int],
        assignment_type: str
    ) -> Tuple[int, int, List[str]]:
        """
        Bulk update assignment type for multiple VPN credentials.

        Args:
            vpn_ids: List of VPN credential IDs
            assignment_type: New type for all VPNs

        Returns:
            Tuple of (success_count, skipped_count, error_messages)
        """
        success_count = 0
        skipped_count = 0
        errors = []

        for vpn_id in vpn_ids:
            success, message = await self.update_assignment_type(vpn_id, assignment_type)
            if success:
                success_count += 1
            else:
                skipped_count += 1
                errors.append(f"VPN {vpn_id}: {message}")

        return success_count, skipped_count, errors

    async def get_instance_pool_stats(self, event_id: Optional[int] = None) -> dict:
        """
        Get statistics for INSTANCE_AUTO_ASSIGN VPN pool, for one event when
        ``event_id`` is given.

        Returns:
            Dict with total, available, and assigned counts, plus the global
            ``unscoped_count`` (rows with no event).
        """
        total_q = (
            select(func.count(VPNCredential.id))
            .where(VPNCredential.assignment_type == "INSTANCE_AUTO_ASSIGN")
        )
        available_q = (
            select(func.count(VPNCredential.id))
            .where(
                VPNCredential.assignment_type == "INSTANCE_AUTO_ASSIGN",
                VPNCredential.is_available == True
            )
        )
        if event_id is not None:
            total_q = total_q.where(VPNCredential.event_id == event_id)
            available_q = available_q.where(VPNCredential.event_id == event_id)

        total = (await self.session.execute(total_q)).scalar() or 0
        available = (await self.session.execute(available_q)).scalar() or 0

        return {
            "total": total,
            "available": available,
            "assigned": total - available,
            "unscoped_count": await self.get_unscoped_count(),
        }

    # ────────────────────────────────────────────────────────────────────────

    async def import_from_zip(
        self,
        zip_content: bytes,
        endpoint: Optional[str] = None,
        assignment_type: str = "USER_REQUESTABLE",
        *,
        event_id: int,
    ) -> Tuple[int, int, List[str]]:
        """
        Import VPN credentials from a ZIP file containing WireGuard configuration files.

        Unused by the app (imports go through ``VPNImportService``); kept for
        tests and a candidate for removal. Every row joins ``event_id``'s pool.

        Validates files by content (presence of PrivateKey, Address, Endpoint)
        rather than file extension, allowing flexibility in file naming.

        Args:
            zip_content: Raw bytes of the ZIP file
            endpoint: Optional VPN server endpoint override for all imported configs
                     (if not provided, will be parsed from each config file)
            assignment_type: Type of assignment (USER_REQUESTABLE | INSTANCE_AUTO_ASSIGN | RESERVED)

        Returns:
            Tuple of (imported_count, skipped_count, error_messages)
        """
        imported_count = 0
        skipped_count = 0
        errors = []

        try:
            with zipfile.ZipFile(io.BytesIO(zip_content), 'r') as zf:
                for filename in zf.namelist():
                    # Skip directories
                    if filename.endswith('/'):
                        continue

                    # Skip hidden files and system files
                    basename = filename.split('/')[-1]
                    if basename.startswith('.') or basename.startswith('__'):
                        continue

                    try:
                        # Try to read as text
                        config_content = zf.read(filename).decode('utf-8')

                        # Validate and parse WireGuard config by content
                        vpn = await self._parse_and_create_vpn(
                            config_content, filename, endpoint, assignment_type,
                            event_id=event_id,
                        )
                        if vpn:
                            imported_count += 1
                        else:
                            # File parsed but was duplicate or invalid WireGuard config
                            skipped_count += 1
                    except UnicodeDecodeError:
                        # Binary file, skip silently
                        skipped_count += 1
                    except Exception as e:
                        errors.append(f"{filename}: {str(e)}")
                        skipped_count += 1

        except zipfile.BadZipFile:
            errors.append("Invalid ZIP file")
            return 0, 0, errors

        await self.session.commit()
        return imported_count, skipped_count, errors

    async def _parse_and_create_vpn(
        self,
        config_content: str,
        filename: str,
        endpoint: Optional[str] = None,
        assignment_type: str = "USER_REQUESTABLE",
        *,
        event_id: int,
    ) -> Optional[VPNCredential]:
        """
        Parse a WireGuard config file and create a VPN credential.

        Delegates parsing to ``parse_wireguard_config`` (a pure helper) and
        handles the database + R2 side effects.

        Args:
            config_content: Raw text content of the config file
            filename: Name of the file (for error reporting)
            endpoint: VPN server endpoint to use (optional, will be parsed from config if not provided)
            assignment_type: Type of assignment (USER_REQUESTABLE | INSTANCE_AUTO_ASSIGN | RESERVED)

        Returns:
            VPNCredential object if valid, None if invalid or duplicate

        Raises:
            ValueError: If config is missing required fields
        """
        parsed = parse_wireguard_config(config_content, endpoint_override=endpoint)
        interface_ip, ipv4_address, ipv6_local, ipv6_global = split_addresses(parsed["addresses"])

        # Generate file hash to detect duplicates
        file_hash = hashlib.sha256(config_content.encode()).hexdigest()

        # Check for duplicate
        existing = await self.session.execute(
            select(VPNCredential).where(VPNCredential.file_hash == file_hash)
        )
        if existing.scalar_one_or_none():
            return None  # Skip duplicate

        vpn = VPNCredential(
            interface_ip=interface_ip,
            ipv4_address=ipv4_address,
            ipv6_local=ipv6_local,
            ipv6_global=ipv6_global,
            private_key=parsed["private_key"],
            preshared_key=parsed["preshared_key"],
            endpoint=parsed["endpoint"],
            key_type="vpn",
            mtu=parsed["mtu"],
            dns=parsed["dns"],
            public_key=parsed["public_key"],
            allowed_ips=parsed["allowed_ips"],
            persistent_keepalive=parsed["persistent_keepalive"],
            table=parsed["table"],
            save_config=parsed["save_config"],
            fwmark=parsed["fwmark"],
            file_hash=file_hash,
            assignment_type=assignment_type,
            event_id=event_id,
            is_available=True,
            is_active=True,
        )

        self.session.add(vpn)
        await self.session.flush()

        r2_key = self._make_r2_key(vpn.id)
        if self._upload_to_r2(r2_key, config_content.encode("utf-8")):
            vpn.r2_key = r2_key
        else:
            logger.warning(
                "Failed to upload VPN %d config to R2, downloads will use fallback generation",
                vpn.id,
            )

        return vpn

    async def get_server_settings(self) -> dict:
        """
        Get VPN server settings from database, falling back to environment defaults.

        Returns:
            Dict with public_key, dns_servers, allowed_ips, and mtu
        """
        from app.models.app_setting import AppSetting

        result = await self.session.execute(
            select(AppSetting).where(
                AppSetting.key.in_([
                    'vpn_server_public_key',
                    'vpn_dns_servers',
                    'vpn_allowed_ips',
                    'vpn_mtu'
                ])
            )
        )
        settings_dict = {s.key: s.value for s in result.scalars().all()}

        return {
            'public_key': settings_dict.get('vpn_server_public_key', settings.VPN_SERVER_PUBLIC_KEY),
            'dns_servers': settings_dict.get('vpn_dns_servers', settings.VPN_DNS_SERVERS),
            'allowed_ips': settings_dict.get('vpn_allowed_ips', settings.VPN_ALLOWED_IPS),
            'mtu': settings_dict.get('vpn_mtu', '1420')
        }

    async def generate_wireguard_config(
        self,
        vpn: VPNCredential,
        public_key: str = None,
        dns_servers: str = None,
        allowed_ips: str = None,
        mtu: str = None
    ) -> str:
        """
        Generate WireGuard configuration file content.

        Args:
            vpn: VPN credential object
            public_key: Optional override for server public key (fetched from DB if None)
            dns_servers: Optional override for DNS servers (fetched from DB if None)
            allowed_ips: Optional override for allowed IPs (fetched from DB if None)
            mtu: Optional override for MTU size (fetched from DB if None)
        """
        # Fetch settings from database if not provided
        if public_key is None or dns_servers is None or allowed_ips is None or mtu is None:
            server_settings = await self.get_server_settings()
            public_key = public_key or server_settings['public_key']
            dns_servers = dns_servers or server_settings['dns_servers']
            allowed_ips = allowed_ips or server_settings['allowed_ips']
            mtu = mtu or server_settings['mtu']

        # Parse interface IPs (no spaces after commas to match import format)
        interface_ips = [ip.strip() for ip in vpn.interface_ip.split(",")]
        address_line = ",".join(interface_ips)

        # Use values from original config if present, otherwise fall back to server defaults
        # This ensures generated config matches uploaded config structure for hash verification
        final_dns = vpn.dns if vpn.dns is not None else dns_servers
        final_mtu = vpn.mtu if vpn.mtu is not None else mtu
        final_public_key = vpn.public_key if vpn.public_key is not None else public_key
        final_allowed_ips = vpn.allowed_ips if vpn.allowed_ips is not None else allowed_ips
        final_keepalive = vpn.persistent_keepalive if vpn.persistent_keepalive is not None else "25"

        # Build optional lines only if they were present in original config
        if vpn.dns is not None:
            dns_line = f"DNS = {final_dns}\n"
        else:
            dns_line = ""
        mtu_line = f"MTU = {final_mtu}\n" if vpn.mtu is not None else ""
        table_line = f"Table = {vpn.table}\n" if vpn.table is not None else ""
        save_config_line = f"SaveConfig = {vpn.save_config}\n" if vpn.save_config is not None else ""
        fwmark_line = f"FwMark = {vpn.fwmark}\n" if vpn.fwmark is not None else ""
        preshared_line = f"PresharedKey = {vpn.preshared_key}\n" if vpn.preshared_key else ""
        allowed_ips_line = f"AllowedIPs = {final_allowed_ips}\n" if vpn.allowed_ips is not None else ""
        keepalive_line = f"PersistentKeepalive = {final_keepalive}\n" if vpn.persistent_keepalive is not None else ""

        # Standard WireGuard format: [Interface] section first, then [Peer]
        config = f"""[Interface]
PrivateKey = {vpn.private_key}
Address = {address_line}
{dns_line}{mtu_line}{table_line}{save_config_line}{fwmark_line}
[Peer]
PublicKey = {final_public_key}
{preshared_line}Endpoint = {vpn.endpoint}
{allowed_ips_line}{keepalive_line}"""
        return config

    def get_config_filename(self, user: User, vpn: VPNCredential) -> str:
        """Generate configuration filename."""
        username = user.pandas_username or f"{user.first_name}_{user.last_name}"
        username = "".join(c for c in username if c.isalnum() or c in "._-")
        return f"cyberx_{vpn.key_type}_{username}.conf"

    def format_filename(
        self,
        pattern: str,
        vpn: VPNCredential,
        user: Optional[User] = None,
        index: Optional[int] = None
    ) -> str:
        """
        Generate filename from a pattern with variable substitution.

        Available variables:
        - {username} - User's pandas_username
        - {user_id} - User ID
        - {ipv4_address} - VPN IPv4 address
        - {endpoint} - VPN endpoint
        - {index} - Sequential number
        - {id} - VPN credential ID
        - {batch_id} - Request batch ID (first 8 chars)

        Args:
            pattern: Naming pattern with variables (e.g., "cyberx_{username}_{index}.conf")
            vpn: VPN credential object
            user: Optional user object (required for username/user_id variables)
            index: Optional sequential index

        Returns:
            Formatted filename
        """
        # Build replacement dictionary
        replacements = {
            'id': str(vpn.id),
            'ipv4_address': vpn.ipv4_address or 'unknown',
            'endpoint': vpn.endpoint.replace(':', '_') if vpn.endpoint else 'unknown',
            'batch_id': vpn.request_batch_id[:8] if vpn.request_batch_id else 'unknown',
        }

        if user:
            replacements['username'] = user.pandas_username or f"user{user.id}"
            replacements['user_id'] = str(user.id)
        else:
            replacements['username'] = 'unknown'
            replacements['user_id'] = 'unknown'

        if index is not None:
            replacements['index'] = str(index)
        else:
            replacements['index'] = '1'

        # Perform replacements
        filename = pattern
        for key, value in replacements.items():
            filename = filename.replace(f'{{{key}}}', value)

        # Sanitize filename (remove/replace invalid characters)
        filename = "".join(c if c.isalnum() or c in "._-{}" else "_" for c in filename)

        # Ensure .conf extension
        if not filename.endswith('.conf'):
            filename += '.conf'

        return filename

    async def get_user_request_batches(self, user_id: int) -> List[dict]:
        """
        Get list of VPN request batches for a user.

        Returns:
            List of dicts with batch_id, requested_at, and count
        """

        # Get distinct batch IDs with their timestamps and counts
        result = await self.session.execute(
            select(
                VPNCredential.request_batch_id,
                func.min(VPNCredential.assigned_at).label('requested_at'),
                func.count(VPNCredential.id).label('count')
            )
            .where(
                VPNCredential.assigned_to_user_id == user_id,
                VPNCredential.request_batch_id.isnot(None)
            )
            .group_by(VPNCredential.request_batch_id)
            .order_by(func.min(VPNCredential.assigned_at).desc())
        )

        batches = []
        for row in result.all():
            batches.append({
                'batch_id': row.request_batch_id,
                'requested_at': row.requested_at,
                'count': row.count
            })

        return batches

    async def get_credentials_by_batch(self, user_id: int, batch_id: str) -> List[VPNCredential]:
        """
        Get all VPN credentials for a specific request batch.

        Args:
            user_id: User ID (for security check)
            batch_id: Request batch ID

        Returns:
            List of VPN credentials in this batch
        """
        result = await self.session.execute(
            select(VPNCredential)
            .where(
                VPNCredential.assigned_to_user_id == user_id,
                VPNCredential.request_batch_id == batch_id
            )
            .order_by(VPNCredential.assigned_at)
        )
        return list(result.scalars().all())

    async def delete_credentials(self, vpn_ids: List[int]) -> Tuple[int, List[int], List[str]]:
        """
        Delete multiple VPN credentials by ID, with their R2 config files.

        Goes through the shared chunked helper (commits per chunk; R2 deletes
        off the event loop). A row whose file couldn't be deleted is still
        deleted and reported in the errors.

        Returns:
            Tuple of (deleted_count, failed_ids, error_messages); failed_ids are
            ids with no such row.
        """
        from app.services.vpn_delete_service import delete_credentials_chunked

        result = await delete_credentials_chunked(
            self.session, vpn_ids, self._delete_from_r2,
            parallelism=get_settings().VPN_IMPORT_R2_PARALLELISM,
        )
        errors = [f"VPN {i}: Not found" for i in result.missing_ids]
        errors += [f"R2 file not deleted: {key}" for key in result.failed_keys]
        return len(result.deleted_ids), list(result.missing_ids), errors

    async def delete_all_credentials(self) -> int:
        """
        Delete all VPN credentials.

        Returns:
            Number of credentials deleted
        """
        # Get all credential IDs
        result = await self.session.execute(select(VPNCredential.id))
        vpn_ids = [row[0] for row in result.all()]

        # Delete all
        deleted_count, _, _ = await self.delete_credentials(vpn_ids)

        return deleted_count
