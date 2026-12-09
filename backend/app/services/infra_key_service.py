"""Which private key the portal uses to SSH into a redirector (#147).

Every redirector management path (test connection, stream deploys and access
rules, nginx checks, the status sync, registration) resolves the key here, so
the choice can't drift between copies.

For a redirector built from an instance, the key is the one cloud-init put on
that instance: its fingerprint is saved on the instance at creation
(``Instance.ssh_key_fingerprint``). Candidates, in order:

1. the instance template's own key (if it has one);
2. the key of the event the instance was created for;
3. the currently active event's key.

The first candidate whose public key matches the saved fingerprint wins. When
nothing matches (the key was rotated or removed since), or the instance
predates fingerprints, the first candidate that has a key is used — for
instances without a fingerprint the template is skipped, because template keys
didn't exist when they were built.

BYOD redirectors (no instance) use the active event's key, as before.
"""
import logging
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.event import Event
from app.models.instance import Instance
from app.models.instance_template import InstanceTemplate
from app.models.redirector import Redirector
from app.services.event_service import EventService
from app.utils.encryption import EncryptionError, decrypt_field
from app.utils.ssh_keys import public_key_fingerprint

logger = logging.getLogger(__name__)


class InfraKeyUnavailable(Exception):
    """No usable private key; the message is safe to show to admins."""


@dataclass(frozen=True)
class InfraKey:
    private_key_pem: str
    public_key: Optional[str]
    source: str   # "template" | "event"
    label: str    # template or event name, for messages and audit

    def __repr__(self) -> str:  # never print the key
        return f"InfraKey(source={self.source!r}, label={self.label!r})"


def template_key(template: Optional[InstanceTemplate]) -> Optional[InfraKey]:
    if template is None or not template.ssh_private_key:
        return None
    return InfraKey(decrypt_field(template.ssh_private_key), template.ssh_public_key,
                    "template", template.name)


def event_key(event: Optional[Event]) -> Optional[InfraKey]:
    if event is None or not event.ssh_private_key:
        return None
    try:
        pem = event.get_ssh_private_key()  # field-encrypted (#149)
    except EncryptionError:
        logger.error("Event %s SSH private key could not be decrypted (check ENCRYPTION_KEY)", event.id)
        return None
    return InfraKey(pem, event.ssh_public_key, "event", event.name)


async def resolve_for_instance(db: AsyncSession, instance: Instance) -> InfraKey:
    template = (await db.get(InstanceTemplate, instance.instance_template_id)
                if instance.instance_template_id else None)
    inst_event = await db.get(Event, instance.event_id) if instance.event_id else None
    active = await EventService(db).get_active_event()

    candidates = [k for k in (template_key(template), event_key(inst_event), event_key(active)) if k]
    if instance.ssh_key_fingerprint:
        for k in candidates:
            if public_key_fingerprint(k.public_key) == instance.ssh_key_fingerprint:
                return k
        logger.warning(
            "Instance %s: no stored key matches its SSH key fingerprint; trying the "
            "current template/event key", instance.id,
        )
    else:
        candidates = [k for k in candidates if k.source != "template"]
    if candidates:
        return candidates[0]
    raise InfraKeyUnavailable(
        "No SSH private key is available for this instance. Generate a key pair "
        "for its template or event, or switch the redirector to a BYOD key."
    )


async def resolve_for_redirector(db: AsyncSession, redirector: Redirector) -> InfraKey:
    """Key for a redirector with use_infrastructure_key=True."""
    if redirector.instance_id:
        instance = await db.get(Instance, redirector.instance_id)
        if instance is not None:
            return await resolve_for_instance(db, instance)
    key = event_key(await EventService(db).get_active_event())
    if key is None:
        raise InfraKeyUnavailable(
            "This redirector uses the infrastructure key, but the active event has "
            "no SSH key pair. Generate one in Event settings or switch to a BYOD key."
        )
    return key
