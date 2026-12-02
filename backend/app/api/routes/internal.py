"""Internal endpoints for the Cloudflare Workers (cron + queue consumer).

Authentication: a shared secret in the ``X-Internal-Auth`` header, compared in
constant time against INTERNAL_API_SECRET. With the secret unset every route
returns 404, so this router is inert on deployments that don't use it.

These routes are not meant to be reachable from the internet once the edge
Worker is in front: the edge Worker strips/blocks ``/api/internal/*`` from
public traffic and only the cron/consumer Workers reach them (service
binding). On Render they are reachable but secret-protected.
"""
from __future__ import annotations

import asyncio
import contextvars
import hmac
import logging
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.dependencies import get_db
from app.tasks.registry import JOBS

logger = logging.getLogger(__name__)

AUTH_HEADER = "X-Internal-Auth"
EXTERNAL_STATUS_SERVICE = "external-cron"
MAX_PASSES = 4
MAX_PASS_INTERVAL_SECONDS = 60

# In-process guard: the cron Worker also holds a Durable Object lock, but a
# local lock stops a retried request overlapping a run still in progress.
_job_locks: dict[str, asyncio.Lock] = {}

# Most existing jobs catch their own exceptions and only log them, so "the job
# returned" doesn't mean "the job worked". While a job runs, ERROR records
# emitted from its own task (and tasks it spawns, which inherit the context)
# are collected here; concurrent requests can't add to another job's bucket.
_job_errors: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "cyberx_internal_job_errors", default=None
)


class _JobErrorCollector(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.ERROR)

    def emit(self, record: logging.LogRecord) -> None:
        bucket = _job_errors.get()
        if bucket is not None:
            bucket.append(record.name)  # logger name only: messages may contain personal data


if not any(isinstance(h, _JobErrorCollector) for h in logging.getLogger().handlers):
    logging.getLogger().addHandler(_JobErrorCollector())


def require_internal_auth(request: Request) -> None:
    secret = get_settings().INTERNAL_API_SECRET
    if not secret:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")
    supplied = request.headers.get(AUTH_HEADER, "")
    if not hmac.compare_digest(supplied.encode(), secret.encode()):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")


router = APIRouter(
    prefix="/api/internal",
    tags=["Internal"],
    include_in_schema=False,
    dependencies=[Depends(require_internal_auth)],
)


@router.get("/jobs")
async def list_jobs():
    return {
        "scheduler_mode": get_settings().SCHEDULER_MODE,
        "jobs": [
            {"name": s.name, "event_only": s.event_only, "description": s.description}
            for s in JOBS.values()
        ],
    }


async def _record_run(name: str, ok: bool, duration_ms: int, error: str | None) -> None:
    """Upsert this run into the scheduler_status row for external cron.

    Best effort: a failure here must not turn a successful job into a 500.
    """
    from app.database import AsyncSessionLocal
    from app.models.scheduler_status import SchedulerStatus

    now = datetime.now(timezone.utc)
    try:
        async with AsyncSessionLocal() as session:
            # Jobs finish concurrently (the cron Worker fires several per minute),
            # and each rewrites the whole jobs list. Create the row race-free, then
            # lock it so one job's update can't overwrite another's (lost update).
            if session.bind.dialect.name == "postgresql":
                from sqlalchemy.dialects.postgresql import insert as dialect_insert
            else:
                from sqlalchemy.dialects.sqlite import insert as dialect_insert
            await session.execute(
                dialect_insert(SchedulerStatus)
                .values(service_name=EXTERNAL_STATUS_SERVICE, is_running=True, jobs=[],
                        last_heartbeat=now, updated_at=now)
                .on_conflict_do_nothing(index_elements=["service_name"])
            )
            row = (await session.execute(
                select(SchedulerStatus)
                .where(SchedulerStatus.service_name == EXTERNAL_STATUS_SERVICE)
                .with_for_update()
            )).scalar_one()
            jobs = [j for j in (row.jobs or []) if j.get("id") != name]
            jobs.append({
                "id": name,
                "name": JOBS[name].description,
                "last_run": now.isoformat(),
                "ok": ok,
                "duration_ms": duration_ms,
                "error": error,
                "trigger": "cloudflare-cron",
            })
            row.jobs = sorted(jobs, key=lambda j: j["id"])
            row.is_running = True
            row.last_heartbeat = now
            row.updated_at = now
            await session.commit()
    except Exception:
        logger.warning("Could not record external job run for %s", name, exc_info=True)


@router.post("/jobs/{name}")
async def run_job(
    name: str,
    passes: int = Query(1, ge=1, le=MAX_PASSES),
    pass_interval: int = Query(30, ge=0, le=MAX_PASS_INTERVAL_SECONDS),
):
    """Run one registered job now and wait for it to finish.

    ``passes``/``pass_interval`` let a once-a-minute cron drive jobs that ran
    every 30s under APScheduler (passes=2, pass_interval=30).
    """
    spec = JOBS.get(name)
    if spec is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown job: {name}")

    lock = _job_locks.setdefault(name, asyncio.Lock())
    if lock.locked():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Job {name} is already running")

    async with lock:
        started = time.monotonic()
        errors: list[str] = []
        token = _job_errors.set(errors)
        try:
            for i in range(passes):
                if i:
                    await asyncio.sleep(pass_interval)
                await spec.func()
        except Exception as e:
            _job_errors.reset(token)
            duration_ms = int((time.monotonic() - started) * 1000)
            logger.exception("Internal job %s failed", name)
            await _record_run(name, False, duration_ms, type(e).__name__)
            raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Job {name} failed")
        _job_errors.reset(token)
        duration_ms = int((time.monotonic() - started) * 1000)

    if errors:
        # The job swallowed its errors but logged them: report it as such.
        await _record_run(name, False, duration_ms, f"{len(errors)} error log(s)")
        logger.warning("Internal job %s finished with %d logged error(s)", name, len(errors))
        return {
            "job": name, "status": "errors", "errors": len(errors),
            "error_loggers": sorted(set(errors)), "passes": passes, "duration_ms": duration_ms,
        }

    await _record_run(name, True, duration_ms, None)
    logger.info("Internal job %s finished in %d ms (%d pass(es))", name, duration_ms, passes)
    return {"job": name, "status": "ok", "passes": passes, "duration_ms": duration_ms}


@router.post("/webhooks/keycloak")
async def keycloak_from_queue(request: Request, db: AsyncSession = Depends(get_db)):
    """Keycloak event already signature-checked by the webhooks Worker.

    Returns 5xx on failure so the queue consumer retries (and eventually
    dead-letters) the message.
    """
    from app.api.routes.webhooks import handle_keycloak_event

    try:
        data = await request.json()
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON body")
    try:
        return await handle_keycloak_event(data, db)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception:
        logger.exception("Keycloak event from queue failed")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Processing error")


@router.post("/webhooks/sendgrid")
async def sendgrid_from_queue(request: Request, db: AsyncSession = Depends(get_db)):
    """Fallback path: the consumer forwards SendGrid batches here when it is
    configured without Hyperdrive (SENDGRID_SINK=portal). Same ingest code as
    the public webhook."""
    from app.services.email_event_ingest import ingest_sendgrid_events

    try:
        events = await request.json()
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON body")
    if not isinstance(events, list):
        events = [events]
    try:
        result = await ingest_sendgrid_events(db, events)
    except Exception:
        logger.exception("SendGrid batch from queue failed")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Processing error")
    return {"status": "ok", **result.as_dict()}
