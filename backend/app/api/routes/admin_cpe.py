"""Admin API routes for CPE certificate management."""
import logging
from typing import Optional, List

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.dependencies import get_db, require_permission
from app.models.user import User
from app.models.event import Event
from app.models.cpe_certificate import CPECertificate
from app.services.cpe_certificate_service import CPECertificateService
from app.services.audit_service import AuditService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin/cpe", tags=["Admin - CPE Certificates"])


async def _reject_if_event_archived(db: AsyncSession, event_id: int) -> None:
    """400 if the given event is archived — mutations are blocked post-archive."""
    event = await db.get(Event, event_id)
    if event and event.is_archived:
        raise HTTPException(
            status_code=400,
            detail="Cannot modify certificates on an archived event.",
        )


async def _reject_if_certificate_event_archived(db: AsyncSession, certificate_id: int) -> None:
    """400 if the cert's parent event is archived."""
    cert = await db.get(CPECertificate, certificate_id)
    if cert:
        await _reject_if_event_archived(db, cert.event_id)


# --- Request/Response Models ---

class IssueCertificateRequest(BaseModel):
    user_id: int
    event_id: int
    skip_eligibility: bool = False


class BulkIssueRequest(BaseModel):
    event_id: int
    user_ids: List[int]
    skip_eligibility: bool = False


class BulkRegenerateRequest(BaseModel):
    event_id: int
    certificate_ids: Optional[List[int]] = None


class RevokeCertificateRequest(BaseModel):
    reason: str


# --- Endpoints ---

@router.get("/eligibility/{event_id}")
async def check_bulk_eligibility(
    event_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("cpe.manage")),
):
    """Check CPE eligibility for all confirmed participants of an event."""
    event = await db.get(Event, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    if not event.start_date or not event.end_date:
        raise HTTPException(
            status_code=400,
            detail="Event must have start_date and end_date set for eligibility checking"
        )

    service = CPECertificateService(db)
    results = await service.bulk_check_eligibility(event)

    eligible_count = sum(1 for r in results if r["eligible"])

    return {
        "event_id": event_id,
        "event_name": event.name,
        "is_archived": bool(event.is_archived),
        # "snapshot" for archived events: criteria come from each issued
        # certificate, not recomputed (archive deleted the VPN credentials).
        "criteria_source": "snapshot" if event.is_archived else "live",
        "total_participants": len(results),
        "eligible_count": eligible_count,
        "ineligible_count": len(results) - eligible_count,
        "participants": results,
    }


@router.get("/eligibility/{event_id}/{user_id}")
async def check_user_eligibility(
    event_id: int,
    user_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("cpe.manage")),
):
    """Check CPE eligibility for a single participant."""
    event = await db.get(Event, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    if not event.start_date or not event.end_date:
        raise HTTPException(
            status_code=400,
            detail="Event must have start_date and end_date set"
        )

    user = await db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    service = CPECertificateService(db)
    result = await service.check_eligibility(user_id, event)
    result["email"] = user.email
    result["first_name"] = user.first_name
    result["last_name"] = user.last_name

    return result


@router.post("/issue")
async def issue_certificate(
    request_body: IssueCertificateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("cpe.manage")),
):
    """Issue a CPE certificate to a single user.

    Automatically manages the Gotenberg sidecar (Render or Cloudflare) for PDF generation.
    """
    from app.services.sidecar_manager import get_sidecar_manager

    await _reject_if_event_archived(db, request_body.event_id)

    from app.services.cpe_job_service import running_job
    if job := await running_job(db, request_body.event_id):
        # Two runs at once could both issue a certificate to the same person.
        raise HTTPException(
            status_code=409, detail=f"A bulk certificate job is running for this event (job {job.id}); try again when it finishes",
        )

    render = get_sidecar_manager()
    service = CPECertificateService(db)
    audit = AuditService(db)

    # Pre-validate before spending ~18s starting Gotenberg
    try:
        await service.validate_can_issue(
            user_id=request_body.user_id,
            event_id=request_body.event_id,
            skip_eligibility=request_body.skip_eligibility,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    try:
        if render.enabled:
            ready = await render.start_gotenberg()
            if not ready:
                logger.warning("Gotenberg not ready - certificate will be created without PDF")

        cert = await service.issue_certificate(
            user_id=request_body.user_id,
            event_id=request_body.event_id,
            issued_by_user_id=current_user.id,
            skip_eligibility=request_body.skip_eligibility,
        )
        await db.commit()

        await audit.log_certificate_issue(
            user_id=current_user.id,
            target_user_id=request_body.user_id,
            certificate_id=cert.id,
            event_id=request_body.event_id,
            certificate_number=cert.certificate_number,
            ip_address=request.client.host if request.client else None,
        )

        return {
            "status": "ok",
            "certificate_id": cert.id,
            "certificate_number": cert.certificate_number,
            "pdf_generated": cert.pdf_storage_key is not None,
        }

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    finally:
        if render.enabled:
            await render.stop_gotenberg()


async def _event_for_bulk_job(db: AsyncSession, event_id: int) -> Event:
    """404 if the event doesn't exist, 400 if it's archived."""
    event = await db.get(Event, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    await _reject_if_event_archived(db, event_id)
    return event


@router.post("/issue/bulk", status_code=202)
async def bulk_issue_certificates(
    request_body: BulkIssueRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("cpe.manage")),
):
    """Start issuing CPE certificates in bulk, in the background.

    Returns 202 with the job; poll GET /jobs/{id} (or /events/{event_id}/jobs/latest)
    for progress. A run over many people takes minutes, longer than a request
    may stay open. Running it again after an interruption skips everyone who
    already has a certificate.
    """
    from app.services.cpe_job_service import CPEJobInProgressError, start_issue_job

    await _event_for_bulk_job(db, request_body.event_id)
    if not request_body.user_ids:
        raise HTTPException(status_code=400, detail="No participants selected")
    try:
        job = await start_issue_job(
            db, request_body.event_id, request_body.user_ids,
            actor_user_id=current_user.id, skip_eligibility=request_body.skip_eligibility,
            ip_address=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
        )
    except CPEJobInProgressError as e:
        raise HTTPException(
            status_code=409, detail=f"A certificate job is already running for this event (job {e.job.id})",
        )
    return {"status": "started", "job": job.to_dict()}


@router.get("/jobs/{job_id}")
async def get_cpe_job(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("cpe.manage")),
):
    """One bulk issue / regenerate job: status, done/total, counts, failures."""
    from app.services.cpe_job_service import get_job

    job = await get_job(db, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="CPE job not found")
    return {"job": job.to_dict()}


@router.get("/events/{event_id}/jobs/latest")
async def get_latest_cpe_job(
    event_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("cpe.manage")),
):
    """The event's most recent bulk job, or null (the page resumes showing a running one)."""
    from app.services.cpe_job_service import get_latest_job

    job = await get_latest_job(db, event_id)
    return {"job": job.to_dict() if job else None}


@router.get("/certificates/{event_id}")
async def list_certificates(
    event_id: int,
    status_filter: Optional[str] = Query(None, alias="status"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("cpe.manage")),
):
    """List all certificates for an event."""
    event = await db.get(Event, event_id)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")

    service = CPECertificateService(db)
    certificates = await service.get_certificates_for_event(event_id, status=status_filter)

    # Enrich with user info (prefer snapshots, fall back to live lookup).
    # One query for every live user, not one per certificate (#142).
    user_ids = {c.user_id for c in certificates if c.user_id}
    users = {}
    if user_ids:
        users = {
            u.id: u for u in (await db.execute(
                select(User).where(User.id.in_(user_ids))
            )).scalars().all()
        }

    # Counts across all statuses, so the stat cards don't follow the filter.
    status_counts = dict((await db.execute(
        select(CPECertificate.status, func.count(CPECertificate.id))
        .where(CPECertificate.event_id == event_id)
        .group_by(CPECertificate.status)
    )).all())
    missing_pdf = (await db.execute(
        select(func.count(CPECertificate.id)).where(
            CPECertificate.event_id == event_id,
            CPECertificate.status != "revoked",
            CPECertificate.pdf_storage_key.is_(None),
        )
    )).scalar() or 0

    items = []
    for cert in certificates:
        email = cert.user_email
        first_name = None
        last_name = None
        user = users.get(cert.user_id) if cert.user_id else None
        if user:
            email = email or user.email
            first_name = user.first_name
            last_name = user.last_name
        # If no live user, split snapshot name into first/last
        if not first_name and cert.user_name:
            parts = cert.user_name.split(" ", 1)
            first_name = parts[0]
            last_name = parts[1] if len(parts) > 1 else None

        items.append({
            "id": cert.id,
            "certificate_number": cert.certificate_number,
            "user_id": cert.user_id,
            "email": email,
            "first_name": first_name,
            "last_name": last_name,
            "cpe_hours": cert.cpe_hours,
            "status": cert.status,
            "has_nextcloud_login": cert.has_nextcloud_login,
            "has_powerdns_login": cert.has_powerdns_login,
            "has_vpn_assigned": cert.has_vpn_assigned,
            "pdf_generated": cert.pdf_storage_key is not None,
            "created_at": cert.created_at.isoformat() if cert.created_at else None,
            "revoked_at": cert.revoked_at.isoformat() if cert.revoked_at else None,
            "revocation_reason": cert.revocation_reason,
        })

    return {
        "event_id": event_id,
        "event_name": event.name,
        "total": len(items),
        "status_counts": status_counts,
        "missing_pdf_count": missing_pdf,
        "certificates": items,
    }


@router.post("/certificates/{certificate_id}/revoke")
async def revoke_certificate(
    certificate_id: int,
    request_body: RevokeCertificateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("cpe.manage")),
):
    """Revoke an issued certificate."""
    await _reject_if_certificate_event_archived(db, certificate_id)

    service = CPECertificateService(db)
    audit = AuditService(db)

    try:
        cert = await service.revoke_certificate(
            certificate_id=certificate_id,
            revoked_by_user_id=current_user.id,
            reason=request_body.reason,
        )
        await db.commit()

        await audit.log_certificate_revoke(
            user_id=current_user.id,
            certificate_id=cert.id,
            certificate_number=cert.certificate_number,
            reason=request_body.reason,
            ip_address=request.client.host if request.client else None,
        )

        return {
            "status": "ok",
            "certificate_number": cert.certificate_number,
            "revoked_at": cert.revoked_at.isoformat() if cert.revoked_at else None,
        }

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/certificates/{certificate_id}/reinstate")
async def reinstate_certificate(
    certificate_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("cpe.manage")),
):
    """Reinstate a revoked certificate (undo revocation)."""
    await _reject_if_certificate_event_archived(db, certificate_id)

    service = CPECertificateService(db)
    audit = AuditService(db)

    cert = await service.get_certificate_by_id(certificate_id)
    if not cert:
        raise HTTPException(status_code=404, detail="Certificate not found")

    if cert.status != "revoked":
        raise HTTPException(status_code=400, detail="Certificate is not revoked")

    cert.status = "issued"
    cert.revoked_at = None
    cert.revoked_by_user_id = None
    cert.revocation_reason = None
    await db.commit()

    await audit.log(
        action="CERTIFICATE_REINSTATE",
        user_id=current_user.id,
        resource_type="CERTIFICATE",
        resource_id=cert.id,
        details={
            "certificate_number": cert.certificate_number,
        },
        ip_address=request.client.host if request.client else None,
    )

    return {
        "status": "ok",
        "certificate_number": cert.certificate_number,
    }


@router.post("/certificates/{certificate_id}/regenerate")
async def regenerate_certificate_pdf(
    certificate_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("cpe.manage")),
):
    """Regenerate the PDF for an existing certificate.

    Automatically manages the Gotenberg sidecar (Render or Cloudflare):
    starts before conversion, suspends after.
    """
    from app.services.sidecar_manager import get_sidecar_manager

    await _reject_if_certificate_event_archived(db, certificate_id)

    render = get_sidecar_manager()
    service = CPECertificateService(db)

    try:
        if render.enabled:
            ready = await render.start_gotenberg()
            if not ready:
                raise HTTPException(
                    status_code=503,
                    detail="Gotenberg service did not become ready in time"
                )

        cert = await service.regenerate_pdf(certificate_id)
        await db.commit()

        return {
            "status": "ok",
            "certificate_number": cert.certificate_number,
            "pdf_generated_at": cert.pdf_generated_at.isoformat() if cert.pdf_generated_at else None,
        }

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    finally:
        if render.enabled:
            await render.stop_gotenberg()


@router.post("/certificates/regenerate/bulk", status_code=202)
async def bulk_regenerate_pdfs(
    request_body: BulkRegenerateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("cpe.manage")),
):
    """Start regenerating PDFs in the background (see bulk_issue_certificates).

    If certificate_ids is omitted, regenerates all ISSUED certs missing
    PDFs for the event. The job fails if Gotenberg doesn't come up.
    """
    from app.services.cpe_job_service import CPEJobInProgressError, start_regenerate_job

    await _event_for_bulk_job(db, request_body.event_id)
    try:
        job = await start_regenerate_job(
            db, request_body.event_id, request_body.certificate_ids, actor_user_id=current_user.id,
        )
    except CPEJobInProgressError as e:
        raise HTTPException(
            status_code=409, detail=f"A certificate job is already running for this event (job {e.job.id})",
        )
    return {"status": "started", "job": job.to_dict()}

