"""Admin routes for managing participant actions."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from typing import List, Optional
from datetime import datetime, timezone
import uuid

from app.database import get_db
from app.models.user import User
from app.models.participant_action import ParticipantAction, ActionType, ActionStatus
from app.models.event import Event
from app.models.email_template import EmailTemplate
from app.dependencies import require_permission
from app.services.workflow_service import WorkflowService
from app.services.email_queue_service import EmailQueueService
from app.models.email_workflow import WorkflowTriggerEvent
from app.services.audit_service import AuditService
from app.services import action_deadline_service as deadlines
from pydantic import BaseModel

router = APIRouter(prefix="/api/admin/actions", tags=["admin-actions"])


def _deadline_text(deadline: Optional[datetime]) -> str:
    """Deadline for notification emails, in UTC."""
    if deadline is None:
        return "No deadline"
    if deadline.tzinfo is None:
        return deadline.strftime("%Y-%m-%d %H:%M")
    return deadline.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


# Schemas
class BulkActionCreate(BaseModel):
    """Request to create action for multiple participants."""
    action_type: str  # ActionType value
    title: str
    description: Optional[str] = None
    deadline: Optional[datetime] = None
    deadline_strict: bool = False  # strict: answers after the deadline are refused (#137)
    user_ids: List[int]  # Empty list means "all confirmed participants"
    send_notification: bool = True
    email_template_id: Optional[int] = None  # Optional custom SendGrid template


class ActionResponse(BaseModel):
    """Response for participant action."""
    id: int
    user_id: Optional[int] = None
    user_email: str
    user_name: str
    event_id: int
    batch_id: Optional[str]
    action_type: str
    title: str
    description: Optional[str]
    status: str
    responded_at: Optional[datetime]
    response_note: Optional[str]
    deadline: Optional[datetime]
    deadline_strict: bool = False
    created_at: datetime


@router.post("/bulk")
async def create_bulk_action(
    data: BulkActionCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("actions.manage"))
):
    """
    Create action for selected participants or all confirmed participants.

    If user_ids is empty, applies to all confirmed participants for current event.
    """
    if data.deadline_strict and data.deadline is None:
        raise HTTPException(status_code=400, detail="A strict deadline needs a deadline")

    # Get current active event
    event_result = await db.execute(
        select(Event).where(Event.is_active == True)
    )
    event = event_result.scalar_one_or_none()
    if not event:
        raise HTTPException(status_code=400, detail="No active event found")

    # Determine target users
    if data.user_ids:
        # Specific users selected
        user_result = await db.execute(
            select(User).where(User.id.in_(data.user_ids))
        )
        target_users = user_result.scalars().all()
    else:
        # All confirmed participants for current event
        from app.models.event import EventParticipation, ParticipationStatus
        user_result = await db.execute(
            select(User)
            .join(EventParticipation, EventParticipation.user_id == User.id)
            .where(EventParticipation.event_id == event.id)
            .where(EventParticipation.status == ParticipationStatus.CONFIRMED.value)
            .where(User.is_active == True)
        )
        target_users = user_result.scalars().all()

    if not target_users:
        raise HTTPException(status_code=400, detail="No target users found")

    # Create actions
    batch_id = f"action_{uuid.uuid4().hex[:12]}"
    created_actions = []
    for user in target_users:
        action = ParticipantAction(
            user_id=user.id,
            user_email=user.email,
            user_name=f"{user.first_name} {user.last_name}",
            event_id=event.id,
            created_by_id=current_user.id,
            batch_id=batch_id,
            action_type=data.action_type,
            title=data.title,
            description=data.description,
            status=ActionStatus.PENDING.value,
            deadline=data.deadline,
            deadline_strict=data.deadline_strict,
            email_template_id=data.email_template_id
        )
        db.add(action)
        created_actions.append(action)

    await db.commit()

    # Send notifications
    if data.send_notification:
        notification_vars = {
            "action_title": data.title,
            "action_description": data.description or "",
            "action_url": "https://staging.events.cyberxredteam.org/portal#actions",
            "deadline": _deadline_text(data.deadline),
            "event_name": event.name
        }

        if data.email_template_id:
            # Use custom SendGrid template via queue
            template_result = await db.execute(
                select(EmailTemplate).where(EmailTemplate.id == data.email_template_id)
            )
            template = template_result.scalar_one_or_none()

            if template:
                queue_service = EmailQueueService(db)
                for action in created_actions:
                    await queue_service.enqueue_email(
                        user_id=action.user_id,
                        template_name=template.name,
                        priority=3,
                        custom_vars=notification_vars,
                        force=True,
                    )
                    action.notification_sent = True
                    action.notification_sent_at = datetime.now(timezone.utc)
        else:
            # Use workflow system (default)
            # Try action-type-specific trigger first, fall back to generic ACTION_ASSIGNED
            action_type_trigger_map = {
                ActionType.IN_PERSON_ATTENDANCE.value: WorkflowTriggerEvent.ACTION_ASSIGNED_IN_PERSON_ATTENDANCE,
                ActionType.SURVEY_COMPLETION.value: WorkflowTriggerEvent.ACTION_ASSIGNED_SURVEY_COMPLETION,
                ActionType.ORIENTATION_RSVP.value: WorkflowTriggerEvent.ACTION_ASSIGNED_ORIENTATION_RSVP,
                ActionType.DOCUMENT_REVIEW.value: WorkflowTriggerEvent.ACTION_ASSIGNED_DOCUMENT_REVIEW,
            }
            trigger_event = action_type_trigger_map.get(data.action_type, WorkflowTriggerEvent.ACTION_ASSIGNED)

            workflow_service = WorkflowService(db)
            for action in created_actions:
                await workflow_service.trigger_workflow(
                    trigger_event=trigger_event,
                    user_id=action.user_id,
                    custom_vars=notification_vars,
                    force=True,
                )
                action.notification_sent = True
                action.notification_sent_at = datetime.now(timezone.utc)

        await db.commit()

    # Audit log
    audit_service = AuditService(db)
    await audit_service.log(
        user_id=current_user.id,
        action="bulk_action_create",
        resource_type="participant_action",
        details={"message": f"Created {len(created_actions)} actions of type {data.action_type}"}
    )

    response = {
        "success": True,
        "actions_created": len(created_actions),
        "message": f"Successfully created {len(created_actions)} actions"
    }
    if data.action_type == "in_person_attendance":
        from app.services.minor_service import in_person_guardian_warnings
        warnings = await in_person_guardian_warnings(db, event.id, [u.id for u in target_users])
        if warnings:
            response["warnings"] = warnings
    return response


class BulkActionAssign(BaseModel):
    """Request to assign an existing action batch to additional participants."""
    batch_id: str
    user_ids: List[int]
    send_notification: bool = True


@router.post("/assign")
async def assign_action_to_participants(
    data: BulkActionAssign,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("actions.manage"))
):
    """
    Assign an existing action (by batch_id) to additional participants.

    Copies action_type, title, description, deadline (and whether it's
    strict) and email_template_id from the existing batch. A participant whose
    action in this batch was revoked (cancelled) is reopened as pending.
    Participants whose action is pending, answered or expired are skipped.
    """

    # Find an existing action in this batch to copy properties from
    result = await db.execute(
        select(ParticipantAction).where(
            ParticipantAction.batch_id == data.batch_id
        ).limit(1)
    )
    reference_action = result.scalar_one_or_none()
    if not reference_action:
        raise HTTPException(status_code=404, detail="Batch not found")

    # Users who already have this action. Revoked (cancelled) rows are reopened;
    # any other status is skipped.
    existing_result = await db.execute(
        select(ParticipantAction).where(
            ParticipantAction.batch_id == data.batch_id,
            ParticipantAction.user_id.in_(data.user_ids),
        )
    )
    existing = {a.user_id: a for a in existing_result.scalars().all()}
    reopen = [
        existing[uid] for uid in dict.fromkeys(data.user_ids)
        if uid in existing and existing[uid].status == ActionStatus.CANCELLED.value
    ]

    # Filter to only new users
    new_user_ids = [uid for uid in dict.fromkeys(data.user_ids) if uid not in existing]
    if not new_user_ids and not reopen:
        return {
            "success": True,
            "actions_created": 0,
            "message": "All selected participants already have this action"
        }

    # Verify users exist
    target_users = []
    if new_user_ids:
        user_result = await db.execute(
            select(User).where(User.id.in_(new_user_ids))
        )
        target_users = list(user_result.scalars().all())
    if not target_users and not reopen:
        raise HTTPException(status_code=400, detail="No valid users found")

    # Reopen revoked rows as pending, with the batch's current settings
    created_actions = []
    for action in reopen:
        action.status = ActionStatus.PENDING.value
        action.responded_at = None
        action.response_note = None
        action.deadline = reference_action.deadline
        action.deadline_strict = reference_action.deadline_strict
        action.notification_sent = False
        action.notification_sent_at = None
        created_actions.append(action)

    # Create actions with same properties as existing batch
    for user in target_users:
        action = ParticipantAction(
            user_id=user.id,
            user_email=user.email,
            user_name=f"{user.first_name} {user.last_name}",
            event_id=reference_action.event_id,
            created_by_id=current_user.id,
            batch_id=data.batch_id,
            action_type=reference_action.action_type,
            title=reference_action.title,
            description=reference_action.description,
            status=ActionStatus.PENDING.value,
            deadline=reference_action.deadline,
            deadline_strict=reference_action.deadline_strict,
            email_template_id=reference_action.email_template_id,
        )
        db.add(action)
        created_actions.append(action)

    await db.commit()

    # Send notifications
    if data.send_notification:
        # Load event for notification vars
        event_result = await db.execute(
            select(Event).where(Event.id == reference_action.event_id)
        )
        event = event_result.scalar_one_or_none()

        notification_vars = {
            "action_title": reference_action.title,
            "action_description": reference_action.description or "",
            "action_url": "https://staging.events.cyberxredteam.org/portal#actions",
            "deadline": _deadline_text(reference_action.deadline),
            "event_name": event.name if event else "",
        }

        if reference_action.email_template_id:
            template_result = await db.execute(
                select(EmailTemplate).where(
                    EmailTemplate.id == reference_action.email_template_id
                )
            )
            template = template_result.scalar_one_or_none()
            if template:
                queue_service = EmailQueueService(db)
                for action in created_actions:
                    await queue_service.enqueue_email(
                        user_id=action.user_id,
                        template_name=template.name,
                        priority=3,
                        custom_vars=notification_vars,
                        force=True,
                    )
                    action.notification_sent = True
                    action.notification_sent_at = datetime.now(timezone.utc)
        else:
            action_type_trigger_map = {
                ActionType.IN_PERSON_ATTENDANCE.value: WorkflowTriggerEvent.ACTION_ASSIGNED_IN_PERSON_ATTENDANCE,
                ActionType.SURVEY_COMPLETION.value: WorkflowTriggerEvent.ACTION_ASSIGNED_SURVEY_COMPLETION,
                ActionType.ORIENTATION_RSVP.value: WorkflowTriggerEvent.ACTION_ASSIGNED_ORIENTATION_RSVP,
                ActionType.DOCUMENT_REVIEW.value: WorkflowTriggerEvent.ACTION_ASSIGNED_DOCUMENT_REVIEW,
            }
            trigger_event = action_type_trigger_map.get(
                reference_action.action_type, WorkflowTriggerEvent.ACTION_ASSIGNED
            )
            workflow_service = WorkflowService(db)
            for action in created_actions:
                await workflow_service.trigger_workflow(
                    trigger_event=trigger_event,
                    user_id=action.user_id,
                    custom_vars=notification_vars,
                    force=True,
                )
                action.notification_sent = True
                action.notification_sent_at = datetime.now(timezone.utc)

        await db.commit()

    # Audit log
    audit_service = AuditService(db)
    await audit_service.log(
        user_id=current_user.id,
        action="action_assign_participants",
        resource_type="participant_action",
        details={
            "message": f"Assigned {len(created_actions)} additional participants to action '{reference_action.title}'",
            "batch_id": data.batch_id,
            "reopened": len(reopen),
        }
    )

    message = f"Assigned action to {len(created_actions)} additional participant(s)"
    if reopen:
        message += f" ({len(reopen)} revoked action(s) reopened)"
    response = {
        "success": True,
        "actions_created": len(created_actions) - len(reopen),
        "actions_reopened": len(reopen),
        "message": message,
    }
    if reference_action.action_type == "in_person_attendance":
        from app.services.minor_service import in_person_guardian_warnings
        warnings = await in_person_guardian_warnings(
            db, reference_action.event_id, [a.user_id for a in created_actions]
        )
        if warnings:
            response["warnings"] = warnings
    return response


class BulkActionRevoke(BaseModel):
    """Request to revoke actions by batch_id."""
    batch_id: str


@router.post("/revoke")
async def revoke_actions(
    data: BulkActionRevoke,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("actions.manage"))
):
    """
    Revoke all pending actions in a batch.

    Sets PENDING actions to CANCELLED. Already confirmed/declined actions are not changed.
    """
    from sqlalchemy import and_

    # Find all pending actions in this batch
    result = await db.execute(
        select(ParticipantAction).where(
            and_(
                ParticipantAction.batch_id == data.batch_id,
                ParticipantAction.status == ActionStatus.PENDING.value
            )
        )
    )
    pending_actions = result.scalars().all()

    if not pending_actions:
        return {
            "success": True,
            "actions_revoked": 0,
            "message": "No pending actions to revoke"
        }

    # Cancel the actions
    now = datetime.now(timezone.utc)
    for action in pending_actions:
        action.status = ActionStatus.CANCELLED.value
        action.responded_at = now
        action.response_note = f"Revoked by admin {current_user.email}"

    await db.commit()

    # Audit log
    audit_service = AuditService(db)
    await audit_service.log(
        user_id=current_user.id,
        action="bulk_action_revoke",
        resource_type="participant_action",
        details={
            "message": f"Revoked {len(pending_actions)} pending actions",
            "batch_id": data.batch_id
        }
    )

    return {
        "success": True,
        "actions_revoked": len(pending_actions),
        "message": f"Revoked {len(pending_actions)} pending actions"
    }


class ActionRevokeParticipant(BaseModel):
    """Request to revoke a single participant's action."""
    action_id: int


@router.post("/revoke-participant")
async def revoke_participant_action(
    data: ActionRevokeParticipant,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("actions.manage"))
):
    """
    Revoke a single participant's pending action.

    Only PENDING actions can be revoked. Already confirmed/declined actions are not changed.
    """
    result = await db.execute(
        select(ParticipantAction).where(ParticipantAction.id == data.action_id)
    )
    action = result.scalar_one_or_none()

    if not action:
        raise HTTPException(status_code=404, detail="Action not found")

    if action.status != ActionStatus.PENDING.value:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot revoke action with status '{action.status}'. Only pending actions can be revoked."
        )

    action.status = ActionStatus.CANCELLED.value
    action.responded_at = datetime.now(timezone.utc)
    action.response_note = f"Revoked by admin {current_user.email}"

    await db.commit()

    # Audit log
    audit_service = AuditService(db)
    await audit_service.log(
        user_id=current_user.id,
        action="action_revoke_participant",
        resource_type="participant_action",
        details={
            "message": f"Revoked action for {action.user_email or 'unknown user'}",
            "action_id": action.id,
            "batch_id": action.batch_id,
        }
    )

    return {
        "success": True,
        "action_id": action.id,
        "message": f"Revoked action for {action.user_name or action.user_email or 'user'}"
    }


@router.get("")
async def list_actions(
    event_id: Optional[int] = None,
    action_type: Optional[str] = None,
    status: Optional[str] = None,
    include_archived: bool = False,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("actions.manage"))
):
    """List all participant actions with filters.

    By default, actions on archived events are excluded. Pass
    include_archived=true to include them (the UI groups them separately).
    """
    from sqlalchemy.orm import selectinload
    from app.models.event import Event

    await deadlines.expire_overdue(db)
    query = select(ParticipantAction).options(selectinload(ParticipantAction.user))

    if event_id:
        query = query.where(ParticipantAction.event_id == event_id)
    elif not include_archived:
        # Filter out actions tied to archived events
        archived_subq = select(Event.id).where(Event.is_archived == True)
        query = query.where(~ParticipantAction.event_id.in_(archived_subq))
    if action_type:
        query = query.where(ParticipantAction.action_type == action_type)
    if status:
        query = query.where(ParticipantAction.status == status)

    result = await db.execute(query)
    actions = result.scalars().all()

    # Build response with user info (prefer live user data, fall back to denormalized columns)
    response = []
    for action in actions:
        user = action.user
        response.append(ActionResponse(
            id=action.id,
            user_id=user.id if user else action.user_id,
            user_email=user.email if user else (action.user_email or "deleted user"),
            user_name=f"{user.first_name} {user.last_name}" if user else (action.user_name or "Deleted User"),
            event_id=action.event_id,
            batch_id=action.batch_id,
            action_type=action.action_type,
            title=action.title,
            description=action.description,
            status=action.status,
            responded_at=action.responded_at,
            response_note=action.response_note,
            deadline=action.deadline,
            deadline_strict=bool(action.deadline_strict),
            created_at=action.created_at
        ))

    return response


@router.get("/statistics")
async def get_action_statistics(
    event_id: Optional[int] = None,
    action_type: Optional[str] = None,
    include_archived: bool = False,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("actions.manage"))
):
    """Get summary statistics for actions grouped by batch.

    By default excludes actions from archived events.
    """
    from sqlalchemy import func, case
    from app.models.event import Event

    await deadlines.expire_overdue(db)
    # Group by batch_id for clean separation of batches.
    # Falls back to action_type+title grouping for legacy actions without batch_id.
    query = select(
        ParticipantAction.batch_id,
        ParticipantAction.action_type,
        ParticipantAction.title,
        func.min(ParticipantAction.created_at).label('created_at'),
        func.count(ParticipantAction.id).label('total'),
        func.sum(case((ParticipantAction.status == ActionStatus.CONFIRMED.value, 1), else_=0)).label('confirmed'),
        func.sum(case((ParticipantAction.status == ActionStatus.DECLINED.value, 1), else_=0)).label('declined'),
        func.sum(case((ParticipantAction.status == ActionStatus.PENDING.value, 1), else_=0)).label('pending'),
        func.sum(case((ParticipantAction.status == ActionStatus.CANCELLED.value, 1), else_=0)).label('cancelled'),
        func.sum(case((ParticipantAction.status == ActionStatus.EXPIRED.value, 1), else_=0)).label('expired'),
        func.max(ParticipantAction.deadline).label('deadline'),
        func.max(case((ParticipantAction.deadline_strict.is_(True), 1), else_=0)).label('deadline_strict'),
    ).group_by(
        ParticipantAction.batch_id,
        ParticipantAction.action_type,
        ParticipantAction.title
    ).order_by(func.min(ParticipantAction.created_at).desc())

    if event_id:
        query = query.where(ParticipantAction.event_id == event_id)
    elif not include_archived:
        archived_subq = select(Event.id).where(Event.is_archived == True)
        query = query.where(~ParticipantAction.event_id.in_(archived_subq))
    if action_type:
        query = query.where(ParticipantAction.action_type == action_type)

    result = await db.execute(query)
    stats = result.all()

    return [
        {
            "batch_id": row.batch_id,
            "action_type": row.action_type,
            "title": row.title,
            "created_at": row.created_at,
            "total": row.total,
            "confirmed": row.confirmed,
            "declined": row.declined,
            "pending": row.pending,
            "cancelled": row.cancelled,
            "expired": row.expired or 0,
            "deadline": row.deadline,
            "deadline_strict": bool(row.deadline_strict),
        }
        for row in stats
    ]


class BatchDeadlineUpdate(BaseModel):
    """Make a batch's deadline strict or lenient (#137)."""
    batch_id: str
    deadline_strict: bool


@router.post("/batch-deadline")
async def update_batch_deadline(
    data: BatchDeadlineUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_permission("actions.manage"))
):
    """Switch a batch between a strict and a lenient deadline.

    Strict: pending actions past the deadline expire now. Lenient: actions the
    strict deadline expired are reopened as pending (unless the event is
    archived, which closes them for good).
    """
    reference = (
        await db.execute(
            select(ParticipantAction).where(ParticipantAction.batch_id == data.batch_id).limit(1)
        )
    ).scalar_one_or_none()
    if reference is None:
        raise HTTPException(status_code=404, detail="Batch not found")
    if data.deadline_strict and reference.deadline is None:
        raise HTTPException(status_code=400, detail="This action has no deadline to make strict")

    from sqlalchemy import update
    await db.execute(
        update(ParticipantAction)
        .where(ParticipantAction.batch_id == data.batch_id)
        .values(deadline_strict=data.deadline_strict)
        .execution_options(synchronize_session=False)
    )
    reopened = 0 if data.deadline_strict else await deadlines.reopen_deadline_expired(db, data.batch_id)
    await db.commit()
    expired = await deadlines.expire_overdue(db, batch_id=data.batch_id) if data.deadline_strict else 0

    mode = "strict" if data.deadline_strict else "lenient"
    await AuditService(db).log(
        user_id=current_user.id,
        action="action_deadline_mode",
        resource_type="participant_action",
        details={
            "message": f"Deadline for action '{reference.title}' set to {mode}",
            "batch_id": data.batch_id,
            "deadline_strict": data.deadline_strict,
            "expired": expired,
            "reopened": reopened,
        },
    )
    return {"success": True, "deadline_strict": data.deadline_strict,
            "expired": expired, "reopened": reopened}
