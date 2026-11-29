"""Named registry of periodic jobs, for external schedulers.

APScheduler mode keeps registering jobs through each module's
``schedule_*_job`` function (unchanged). External mode (SCHEDULER_MODE=external)
registers none of them; the Cloudflare cron Worker calls
``POST /api/internal/jobs/{name}`` instead, and that endpoint looks the job up
here. Names match the APScheduler job ids so logs and the admin scheduler
page line up.

``event_only`` marks jobs that only do useful work while an event is being
prepared or run; the cron Worker can pause them between events
(PAUSE_EVENT_JOBS) to cut noise and external API calls.

Keep cloudflare/workers/cron/src/schedule.ts in step with this file
(a pytest checks the names match).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Awaitable, Callable


@dataclass(frozen=True)
class JobSpec:
    name: str
    func: Callable[[], Awaitable[object]]
    event_only: bool
    description: str


async def _email_discovery():
    from app.tasks.bulk_email import discover_and_queue_emails
    await discover_and_queue_emails()


async def _email_batch_processor():
    from app.tasks.bulk_email import process_email_batch
    await process_email_batch()


async def _session_cleanup():
    from app.tasks.session_cleanup import session_cleanup_job
    await session_cleanup_job()


async def _invitation_reminders():
    from app.tasks.invitation_reminders import process_invitation_reminders
    await process_invitation_reminders()


async def _instance_status_sync():
    from app.tasks.instance_status_sync import instance_status_sync_job
    await instance_status_sync_job()


async def _instance_full_sync():
    """The second scheduler's job (services/instance_sync_scheduler.py)."""
    from app.database import AsyncSessionLocal
    from app.services.instance_sync_scheduler import get_scheduler

    sched = get_scheduler()
    if sched.session_maker is None:
        # External mode never calls initialize(); reuse the app's pool
        # instead of building a second engine.
        sched.session_maker = AsyncSessionLocal
    await sched._sync_all_instances()


async def _redirector_status_sync():
    from app.tasks.redirector_status_sync import redirector_status_sync_job
    await redirector_status_sync_job()


async def _license_slot_reaper():
    from app.tasks.license_slot_reaper import license_slot_reaper_job
    await license_slot_reaper_job()


async def _keycloak_sync():
    from app.tasks.keycloak_sync import keycloak_sync_job
    await keycloak_sync_job()


async def _agent_task_timeout():
    from app.tasks.agent_task_timeout import agent_task_timeout_job
    await agent_task_timeout_job()


async def _vpn_import():
    from app.tasks.vpn_import import vpn_import_job
    await vpn_import_job()


async def _vpn_import_cleanup():
    from app.tasks.vpn_import_cleanup import vpn_import_cleanup_job
    await vpn_import_cleanup_job()


async def _vpn_delete():
    from app.tasks.vpn_delete import vpn_delete_job
    await vpn_delete_job()


async def _vpn_delete_cleanup():
    from app.tasks.vpn_delete_cleanup import vpn_delete_cleanup_job
    await vpn_delete_cleanup_job()


async def _data_retention():
    from app.tasks.data_retention import data_retention_job
    await data_retention_job()


_SPECS = [
    JobSpec("email_discovery", _email_discovery, True, "Queue password emails for confirmed participants"),
    JobSpec("email_batch_processor", _email_batch_processor, True, "Send a batch from the email queue"),
    JobSpec("session_cleanup", _session_cleanup, False, "Delete expired/inactive sessions"),
    JobSpec("invitation_reminders", _invitation_reminders, True, "Queue multi-stage invitation reminders"),
    JobSpec("instance_status_sync", _instance_status_sync, True, "Poll providers for BUILDING instances"),
    JobSpec("instance_full_sync", _instance_full_sync, True, "Sync every instance's status from providers"),
    JobSpec("redirector_status_sync", _redirector_status_sync, True, "SSH-test redirectors"),
    JobSpec("license_slot_reaper", _license_slot_reaper, True, "Release expired license slots"),
    JobSpec("keycloak_sync", _keycloak_sync, True, "Push queued credential changes to Keycloak"),
    JobSpec("agent_task_timeout", _agent_task_timeout, True, "Fail stale agent tasks"),
    JobSpec("vpn_import", _vpn_import, False, "Process pending VPN ZIP imports"),
    JobSpec("vpn_import_cleanup", _vpn_import_cleanup, False, "Delete old VPN import jobs"),
    JobSpec("vpn_delete", _vpn_delete, False, "Process pending VPN bulk deletes"),
    JobSpec("vpn_delete_cleanup", _vpn_delete_cleanup, False, "Delete old VPN delete jobs"),
    JobSpec("data_retention", _data_retention, False, "Daily data-retention run"),
]

JOBS: dict[str, JobSpec] = {spec.name: spec for spec in _SPECS}
