"""CPE job: one bulk certificate issue or PDF regeneration run in the background.

POST /api/admin/cpe/issue/bulk and /certificates/regenerate/bulk create a row
and run the work in a background task (app/services/cpe_job_service.py); the
admin UI polls it for progress. Values are always assigned whole (never mutated
in place), so plain JSON columns are enough.

The participant list itself is not stored: a resumed run works from the
current eligibility list, and finished certificates are skipped.
"""
import enum

from sqlalchemy import JSON, TIMESTAMP, Column, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import func

from app.database import Base

JsonType = JSON().with_variant(JSONB(), "postgresql")

# Failures kept on the job (the counts are exact; the list is for the admin to act on).
MAX_FAILURES = 50


class CPEJobKind(str, enum.Enum):
    ISSUE = "issue"
    REGENERATE = "regenerate"


class CPEJobStatus(str, enum.Enum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"        # finished, nothing failed
    PARTIAL = "partial"            # finished, some items failed (see failures)
    FAILED = "failed"              # the run raised (or Gotenberg never came up for a regeneration)
    INTERRUPTED = "interrupted"    # heartbeat stopped (portal restarted); start again to resume


class CPEJob(Base):
    __tablename__ = "cpe_jobs"

    id = Column(Integer, primary_key=True)
    event_id = Column(Integer, ForeignKey("events.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = Column(String(20), nullable=False)
    status = Column(String(20), nullable=False, default=CPEJobStatus.RUNNING.value)
    total = Column(Integer, nullable=False, default=0)
    done = Column(Integer, nullable=False, default=0)
    counts = Column(JsonType, nullable=False, default=dict)      # {"issued": 3, "skipped_existing": 1, ...}
    failures = Column(JsonType, nullable=False, default=list)    # [{"user_id": 7, "error": "..."}] (capped)
    error = Column(Text, nullable=True)                          # set when status=failed
    started_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    started_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    heartbeat_at = Column(TIMESTAMP(timezone=True), server_default=func.now(), nullable=False)
    finished_at = Column(TIMESTAMP(timezone=True), nullable=True)

    __table_args__ = (
        # At most one running CPE job per event: two runs over the same people
        # could both pass the "already has a certificate" check.
        Index(
            "uq_cpe_jobs_one_running_per_event", "event_id", unique=True,
            postgresql_where=text("status = 'running'"), sqlite_where=text("status = 'running'"),
        ),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "event_id": self.event_id,
            "kind": self.kind,
            "status": self.status,
            "total": self.total,
            "done": self.done,
            "counts": self.counts or {},
            "failures": self.failures or [],
            "error": self.error,
            "started_by_user_id": self.started_by_user_id,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "heartbeat_at": self.heartbeat_at.isoformat() if self.heartbeat_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }
