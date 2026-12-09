"""Encrypt event SSH private keys stored as plaintext (#149).

Before #149, Event.ssh_private_key held the PEM in plaintext. Migrations
run without the encryption key, so existing rows are encrypted here, at
portal startup, instead. Idempotent and safe with several containers
starting at once: each row is only updated while it still holds the same
plaintext value.
"""
import logging

from sqlalchemy import and_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.event import Event
from app.utils.encryption import encrypt_field, is_fernet_token

logger = logging.getLogger(__name__)


async def encrypt_plaintext_event_keys(session: AsyncSession) -> int:
    """Encrypt every plaintext event private key; returns how many."""
    rows = (await session.execute(
        select(Event.id, Event.ssh_private_key).where(Event.ssh_private_key.is_not(None))
    )).all()
    done = 0
    for event_id, value in rows:
        if not value or is_fernet_token(value):
            continue
        result = await session.execute(
            update(Event)
            .where(and_(Event.id == event_id, Event.ssh_private_key == value))
            .values(ssh_private_key=encrypt_field(value))
            .execution_options(synchronize_session=False)
        )
        done += result.rowcount or 0
    await session.commit()
    if done:
        logger.info("Encrypted %d plaintext event SSH private key(s)", done)
    return done
