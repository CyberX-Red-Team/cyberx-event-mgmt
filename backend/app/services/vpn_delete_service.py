"""Background VPN bulk-delete job processor.

Mirrors the import job pattern: HTTP handlers create a pending row, a
scheduled task picks it up and runs the delete cooperatively, the admin UI
polls for progress.
"""
import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional, Sequence

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.vpn import VPNCredential
from app.models.vpn_delete_job import (
    VPNDeleteJob,
    VPNDeleteJobMode,
    VPNDeleteJobStatus,
)
from app.utils.r2_client import R2Client

logger = logging.getLogger(__name__)


# Process credentials in batches to keep individual SQL statements
# reasonable and to update progress visibly between chunks.
CHUNK_SIZE = 200

# Cap the number of error messages stored on the job row.
MAX_STORED_ERRORS = 50


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class DeleteCountMismatch(ValueError):
    """The admin confirmed a different number of rows than the filter matches now."""


@dataclass
class DeleteResult:
    """Outcome of ``delete_credentials_chunked`` (whole run, or one chunk)."""
    deleted_ids: list[int] = field(default_factory=list)
    missing_ids: list[int] = field(default_factory=list)  # no such row
    failed_keys: list[str] = field(default_factory=list)  # R2 file not deleted

    def extend(self, other: "DeleteResult") -> None:
        self.deleted_ids.extend(other.deleted_ids)
        self.missing_ids.extend(other.missing_ids)
        self.failed_keys.extend(other.failed_keys)


async def delete_credentials_chunked(
    session: AsyncSession,
    ids: Sequence[int],
    delete_file: Callable[[str], bool],
    *,
    parallelism: int,
    on_chunk: Optional[Callable[[int, int, DeleteResult], Awaitable[None]]] = None,
    keep_rows_on_r2_failure: bool = False,
    chunk_size: int = CHUNK_SIZE,
) -> DeleteResult:
    """Delete VPN credentials and their R2 config files, in chunks.

    Every VPN delete path goes through here (bulk-delete jobs, archive,
    ``VPNService.delete_credentials``). Per chunk: one SELECT for (id, r2_key),
    parallel R2 deletes off the event loop (``asyncio.to_thread`` under a
    semaphore), one ``DELETE ... WHERE id IN (...)``, then ``on_chunk(done,
    total, chunk_result)`` and a commit.

    ``delete_file(key) -> bool`` removes one R2 object. With
    ``keep_rows_on_r2_failure`` a row whose file wasn't deleted (False or an
    exception) is kept, so a rerun retries it; otherwise the row goes anyway
    and the key is only reported.
    """
    ids = list(ids)
    total = len(ids)
    result = DeleteResult()
    sem = asyncio.Semaphore(max(1, parallelism))

    async def _delete_one(key: str) -> bool:
        async with sem:
            try:
                return bool(await asyncio.to_thread(delete_file, key))
            except Exception as e:  # boto3/network error: report, don't abort
                logger.warning("R2 delete failed for %s: %s", key, e)
                return False

    done = 0
    for start in range(0, total, chunk_size):
        chunk_ids = ids[start:start + chunk_size]
        rows = (await session.execute(
            select(VPNCredential.id, VPNCredential.r2_key).where(VPNCredential.id.in_(chunk_ids))
        )).all()
        found = {row[0]: row[1] for row in rows}
        chunk = DeleteResult(missing_ids=[i for i in chunk_ids if i not in found])

        keyed = [(vid, key) for vid, key in found.items() if key]
        oks = await asyncio.gather(*(_delete_one(key) for _, key in keyed))
        failed_ids = set()
        for (vid, key), ok in zip(keyed, oks):
            if not ok:
                chunk.failed_keys.append(key)
                if keep_rows_on_r2_failure:
                    failed_ids.add(vid)

        chunk.deleted_ids = [vid for vid in found if vid not in failed_ids]
        if chunk.deleted_ids:
            await session.execute(
                delete(VPNCredential)
                .where(VPNCredential.id.in_(chunk.deleted_ids))
                .execution_options(synchronize_session=False)
            )
        done += len(chunk_ids)
        result.extend(chunk)
        if on_chunk is not None:
            await on_chunk(done, total, chunk)
        await session.commit()
        await asyncio.sleep(0)  # yield between chunks
    return result


class VPNDeleteService:
    """Manages the lifecycle of VPN bulk-delete jobs."""

    def __init__(self, session: AsyncSession):
        self.session = session
        self.r2 = R2Client.from_settings()
        self.settings = get_settings()

    # ─── public API: HTTP handler entry points ─────────────────────────

    async def queue_delete_by_ids(
        self, vpn_ids: list[int], user_id: Optional[int]
    ) -> VPNDeleteJob:
        """Create a pending bulk-delete job for an explicit id list."""
        if not vpn_ids:
            raise ValueError("No VPN credential IDs provided")
        # Deduplicate and coerce to ints up front so the worker doesn't have
        # to repeat the work and the stored payload is canonical.
        unique_ids = sorted({int(i) for i in vpn_ids})
        job = VPNDeleteJob(
            created_by_user_id=user_id,
            mode=VPNDeleteJobMode.BY_IDS.value,
            target_ids={"items": unique_ids},
            total_credentials=len(unique_ids),
            status=VPNDeleteJobStatus.PENDING.value,
        )
        self.session.add(job)
        await self.session.flush()
        return job

    async def queue_delete_all(self, user_id: Optional[int]) -> VPNDeleteJob:
        """Create a pending bulk-delete job that targets every credential."""
        job = VPNDeleteJob(
            created_by_user_id=user_id,
            mode=VPNDeleteJobMode.ALL.value,
            target_ids=None,
            status=VPNDeleteJobStatus.PENDING.value,
        )
        self.session.add(job)
        await self.session.flush()
        return job

    async def _count_scope(self, event_id: Optional[int]) -> int:
        """Rows of one event's pool, or unscoped rows (``event_id`` None)."""
        cond = (VPNCredential.event_id == event_id) if event_id is not None \
            else VPNCredential.event_id.is_(None)
        return (await self.session.execute(
            select(func.count()).select_from(VPNCredential).where(cond)
        )).scalar() or 0

    async def queue_delete_by_event(
        self, event_id: int, expected_count: int, user_id: Optional[int]
    ) -> VPNDeleteJob:
        """Queue a delete of one event's whole pool. ``expected_count`` must
        equal the pool size now (``DeleteCountMismatch`` otherwise)."""
        current = await self._count_scope(event_id)
        if current != expected_count:
            raise DeleteCountMismatch(
                f"The event has {current} VPN credentials, not {expected_count}; reload and try again"
            )
        job = VPNDeleteJob(
            created_by_user_id=user_id,
            mode=VPNDeleteJobMode.BY_EVENT.value,
            target_ids={"event_id": int(event_id)},
            total_credentials=current,
            status=VPNDeleteJobStatus.PENDING.value,
        )
        self.session.add(job)
        await self.session.flush()
        return job

    async def queue_delete_unscoped(
        self, expected_count: int, user_id: Optional[int]
    ) -> VPNDeleteJob:
        """Queue a delete of every unscoped row (no event). ``expected_count``
        must equal the unscoped count now (``DeleteCountMismatch`` otherwise)."""
        current = await self._count_scope(None)
        if current != expected_count:
            raise DeleteCountMismatch(
                f"There are {current} unscoped VPN credentials, not {expected_count}; reload and try again"
            )
        job = VPNDeleteJob(
            created_by_user_id=user_id,
            mode=VPNDeleteJobMode.UNSCOPED.value,
            target_ids=None,
            total_credentials=current,
            status=VPNDeleteJobStatus.PENDING.value,
        )
        self.session.add(job)
        await self.session.flush()
        return job

    # ─── public API: scheduled task entry points ───────────────────────

    async def claim_next_pending_job(self) -> Optional[VPNDeleteJob]:
        """
        Pick the oldest pending delete job. Single-process deployment, so a
        simple ``status='pending'`` filter is sufficient.
        """
        result = await self.session.execute(
            select(VPNDeleteJob)
            .where(VPNDeleteJob.status == VPNDeleteJobStatus.PENDING.value)
            .order_by(VPNDeleteJob.created_at)
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def process_job(self, job: VPNDeleteJob) -> None:
        """
        Run a pending delete job to completion (or failure).

        Resolves the target id list, then for each chunk:
            1. Bulk-fetch (id, r2_key) for the chunk in one query
            2. Parallel R2 deletes via asyncio.gather + Semaphore, each
               wrapped in to_thread so boto3 does not block the event loop
            3. Single ``DELETE FROM vpn_credentials WHERE id IN (...)`` SQL
            4. Update progress and yield to the event loop
        """
        job.status = VPNDeleteJobStatus.PROCESSING.value
        job.started_at = _utcnow()
        job.processed_credentials = 0
        job.deleted_count = 0
        job.failed_count = 0
        job.errors = {"items": []}
        await self.session.commit()

        try:
            await self._run_delete(job)
        except Exception as e:
            job.status = VPNDeleteJobStatus.FAILED.value
            job.last_error = str(e)
            job.completed_at = _utcnow()
            await self.session.commit()
            logger.exception("VPN delete job %s failed", job.id)
            return

        job.status = VPNDeleteJobStatus.COMPLETED.value
        job.completed_at = _utcnow()
        await self.session.commit()

    async def cleanup_old_jobs(self, retention_days: int) -> int:
        """Delete completed/failed jobs older than the retention window."""
        cutoff = _utcnow() - timedelta(days=retention_days)
        terminal = [
            VPNDeleteJobStatus.COMPLETED.value,
            VPNDeleteJobStatus.FAILED.value,
        ]
        result = await self.session.execute(
            delete(VPNDeleteJob)
            .where(VPNDeleteJob.status.in_(terminal))
            .where(VPNDeleteJob.completed_at.is_not(None))
            .where(VPNDeleteJob.completed_at < cutoff)
        )
        await self.session.commit()
        return result.rowcount or 0

    async def retry_job(self, job_id: int) -> Optional[VPNDeleteJob]:
        """Reset a failed job back to pending so the worker picks it up again."""
        result = await self.session.execute(
            select(VPNDeleteJob).where(VPNDeleteJob.id == job_id)
        )
        job = result.scalar_one_or_none()
        if job is None:
            return None
        if job.status != VPNDeleteJobStatus.FAILED.value:
            return None

        job.status = VPNDeleteJobStatus.PENDING.value
        job.started_at = None
        job.completed_at = None
        job.last_error = None
        job.processed_credentials = 0
        job.deleted_count = 0
        job.failed_count = 0
        job.errors = {"items": []}
        await self.session.commit()
        return job

    async def delete_job(self, job_id: int) -> bool:
        """Delete a completed or failed job. Refuses if currently processing."""
        result = await self.session.execute(
            select(VPNDeleteJob).where(VPNDeleteJob.id == job_id)
        )
        job = result.scalar_one_or_none()
        if job is None:
            return False
        if job.status == VPNDeleteJobStatus.PROCESSING.value:
            raise ValueError("Cannot delete a job while it is processing")
        await self.session.execute(
            delete(VPNDeleteJob).where(VPNDeleteJob.id == job_id)
        )
        await self.session.commit()
        return True

    # ─── internals ─────────────────────────────────────────────────────

    async def _run_delete(self, job: VPNDeleteJob) -> None:
        """The actual delete work. Resolves targets, then chunks through them."""
        target_ids = await self._resolve_target_ids(job)
        job.total_credentials = len(target_ids)
        await self.session.commit()

        if not target_ids:
            return

        async def on_chunk(done: int, total: int, chunk: DeleteResult) -> None:
            for vpn_id in chunk.missing_ids:
                self._record_error(job, f"VPN {vpn_id}: Not found")
            for key in chunk.failed_keys:
                logger.warning("R2 delete failed for key %s during VPN bulk delete", key)
            job.deleted_count += len(chunk.deleted_ids)
            job.processed_credentials = done

        await delete_credentials_chunked(
            self.session, target_ids, self.r2.delete_object,
            parallelism=self.settings.VPN_IMPORT_R2_PARALLELISM,
            on_chunk=on_chunk,
        )

    async def _resolve_target_ids(self, job: VPNDeleteJob) -> list[int]:
        """Build the canonical list of credential ids to delete (at processing time
        for all/by_event/unscoped, so rows added since queueing are included)."""
        query = select(VPNCredential.id).order_by(VPNCredential.id)
        if job.mode == VPNDeleteJobMode.ALL.value:
            pass
        elif job.mode == VPNDeleteJobMode.BY_EVENT.value:
            # Read in Python, never as a JSON SQL predicate (cross-DB trap).
            event_id = (job.target_ids or {}).get("event_id")
            if event_id is None:
                raise ValueError("by_event job has no event_id")
            query = query.where(VPNCredential.event_id == int(event_id))
        elif job.mode == VPNDeleteJobMode.UNSCOPED.value:
            query = query.where(VPNCredential.event_id.is_(None))
        else:
            items = (job.target_ids or {}).get("items") or []
            return [int(i) for i in items]
        return [row[0] for row in (await self.session.execute(query)).all()]

    def _record_error(self, job: VPNDeleteJob, message: str) -> None:
        """Append an error to the job's capped error list."""
        job.failed_count += 1
        existing = (job.errors or {}).get("items") or []
        if len(existing) >= MAX_STORED_ERRORS:
            return
        new_items = list(existing)
        new_items.append(message)
        job.errors = {"items": new_items}
