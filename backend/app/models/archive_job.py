"""Archive job: one run of the event archive cascade in the background.

POST /api/admin/events/{id}/archive creates a row and starts the cascade in a
background task (app/services/archive_job_service.py); the admin UI polls it for
progress. Values are always assigned whole (never mutated in place), so plain
JSON columns are enough.
"""
import enum

from sqlalchemy import JSON, TIMESTAMP, Column, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import func

from app.database import Base

JsonType = JSON().with_variant(JSONB(), "postgresql")


class ArchiveJobStatus(str, enum.Enum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"        # finished, nothing failed
    PARTIAL = "partial"            # finished, some items failed (see failures)
    FAILED = "failed"              # the cascade raised
    INTERRUPTED = "interrupted"    # heartbeat stopped (portal restarted); start again to resume


FINISHED_STATUSES = {ArchiveJobStatus.SUCCEEDED.value, ArchiveJobStatus.PARTIAL.value, ArchiveJobStatus.FAILED.value}


class ArchiveJob(Base):
    __tablename__ = "archive_jobs"

    id = Column(Integer, primary_key=True)
    event_id = Column(Integer, ForeignKey("events.id", ondelete="CASCADE"), nullable=False, index=True)
    status = Column(String(20), nullable=False, default=ArchiveJobStatus.RUNNING.value)
    step = Column(String(40), nullable=True)
    progress = Column(JsonType, nullable=False, default=dict)    # {"instances": {"done": 3, "total": 10}}
    counts = Column(JsonType, nullable=True)                     # final per-step counts
    failures = Column(JsonType, nullable=False, default=list)    # ["Instance 12: ...", "CA chain 3: ..."]
    error = Column(Text, nullable=True)                          # set when status=failed
    started_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    started_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    heartbeat_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    finished_at = Column(TIMESTAMP(timezone=True), nullable=True)

    __table_args__ = (
        # At most one running archive per event.
        Index(
            "uq_archive_jobs_one_running_per_event", "event_id", unique=True,
            postgresql_where=text("status = 'running'"), sqlite_where=text("status = 'running'"),
        ),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "event_id": self.event_id,
            "status": self.status,
            "step": self.step,
            "progress": self.progress or {},
            "counts": self.counts,
            "failures": self.failures or [],
            "error": self.error,
            "started_by_user_id": self.started_by_user_id,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "heartbeat_at": self.heartbeat_at.isoformat() if self.heartbeat_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }
