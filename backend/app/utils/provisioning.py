"""Shared rules for self-service provisioning of paid cloud resources.

Used by redirector provisioning (#128). The per-template cap and test-mode
instance provisioning (#35) reuse the same helpers:

- ``is_admin`` / ``is_sponsor``: role tests that accept either the legacy
  ``role`` string or the dynamic role's ``base_type`` (the two can drift; see #52).
- ``provisioning_open``: the availability rule shared with VPN requests,
  ``vpn_available or (test_mode and sponsor)``.
- ``provision_lock``: a Postgres advisory lock held across check-and-create.
"""
import asyncio
import time
import zlib
from contextlib import asynccontextmanager

from sqlalchemy import inspect as sa_inspect, text

# Advisory-lock namespaces (first argument of the two-key pg advisory lock).
USER_REDIRECTOR_LOCK_NS = 128001  # key: user id
TEMPLATE_LOCK_NS = 35001          # key: template id (#35)
PROVIDER_LOCK_NS = 129001         # key: provider_lock_key(provider) (#129)


def provider_lock_key(provider: str) -> int:
    """Stable int key for a provider name (advisory-lock keys are ints)."""
    return zlib.crc32((provider or "").lower().encode()) & 0x7FFFFFFF


# App setting: max non-deleted redirector instances per non-admin user. 0 = unlimited.
REDIRECTOR_MAX_PER_USER_KEY = "redirector_max_per_user"


async def get_redirector_max_per_user(session) -> int:
    """The per-user redirector cap; missing, empty, invalid or negative means 0 (unlimited)."""
    from sqlalchemy import select
    from app.models.app_setting import AppSetting

    value = (await session.execute(
        select(AppSetting.value).where(AppSetting.key == REDIRECTOR_MAX_PER_USER_KEY)
    )).scalar_one_or_none()
    try:
        return max(int(value), 0) if value else 0
    except ValueError:
        return 0


class ProvisioningBusy(Exception):
    """The provisioning lock wasn't free in time; routes answer 409 "try again"."""


def _role_base_type(user) -> str | None:
    """role_obj.base_type when the relationship is already loaded (never lazy-loads:
    a lazy load on an async session raises MissingGreenlet)."""
    if "role_obj" in sa_inspect(user).unloaded:
        return None
    role = user.role_obj
    return role.base_type if role is not None else None


def is_admin(user) -> bool:
    return bool(user.is_admin_role or _role_base_type(user) == "admin")


def is_sponsor(user) -> bool:
    """Sponsor or admin, by either the legacy role or the dynamic role."""
    return bool(user.is_sponsor_role or _role_base_type(user) in ("sponsor", "admin"))


def provisioning_open(user, event) -> bool:
    """Self-service provisioning is open: for everyone once the event's VPN is
    available, and for sponsors early while the event is in test mode."""
    return bool(event.vpn_available or (event.test_mode and is_sponsor(user)))


@asynccontextmanager
async def provision_lock(session, namespace: int, key: int, wait_seconds: float = 20.0):
    """Hold pg_try_advisory_xact_lock(namespace, key) on a dedicated connection.

    A row lock taken in the request session isn't enough: instance creation commits
    part-way through (VPN reservation) and that commit would release it. This lock
    lives in its own transaction on its own connection, so it's held until the block
    exits, whatever the request session commits. It's a try-lock with a bounded
    wait, so a burst can't queue past the edge's request timeout.

    Uses ``session.bind`` (the engine this request runs on). No-op on SQLite.
    """
    bind = session.bind
    if bind.dialect.name != "postgresql":
        yield
        return
    deadline = time.monotonic() + wait_seconds
    while True:
        conn = await bind.connect()
        trans = await conn.begin()
        try:
            got = (await conn.execute(
                text("select pg_try_advisory_xact_lock(:ns, :k)"),
                {"ns": namespace, "k": key},
            )).scalar()
        except BaseException:
            await trans.rollback()
            await conn.close()
            raise
        if got:
            break
        await trans.rollback()
        await conn.close()
        if time.monotonic() >= deadline:
            raise ProvisioningBusy()
        await asyncio.sleep(0.25)
    try:
        yield
    finally:
        await trans.rollback()  # ends the transaction, which releases the lock
        await conn.close()
