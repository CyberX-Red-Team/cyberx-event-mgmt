"""Participant routes for viewing and responding to actions."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, update
from typing import Optional
from datetime import datetime, timezone

from app.database import get_db
from app.models.user import User
from app.models.event import Event
from app.models.participant_action import ParticipantAction, ActionStatus
from app.dependencies import get_current_user
from app.services.audit_service import AuditService
from app.services import action_deadline_service as deadlines
from pydantic import BaseModel

router = APIRouter(prefix="/api/participants/actions", tags=["participant-actions"])


class ActionRespondRequest(BaseModel):
    """Request to respond to an action."""
    status: str  # "confirmed" or "declined"
    response_note: Optional[str] = None


class ActionListResponse(BaseModel):
    """Response for participant action list."""
    id: int
    action_type: str
    title: str
    description: Optional[str]
    status: str
    responded_at: Optional[datetime]
    response_note: Optional[str]
    deadline: Optional[datetime]
    deadline_strict: bool = False
    created_at: datetime


@router.get("/my-actions")
async def get_my_actions(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get all actions assigned to current user."""
    await deadlines.expire_overdue(db, user_id=current_user.id)
    result = await db.execute(
        select(ParticipantAction)
        .where(ParticipantAction.user_id == current_user.id)
        .order_by(ParticipantAction.created_at.desc())
    )
    actions = result.scalars().all()

    return [
        ActionListResponse(
            id=action.id,
            action_type=action.action_type,
            title=action.title,
            description=action.description,
            status=action.status,
            responded_at=action.responded_at,
            response_note=action.response_note,
            deadline=action.deadline,
            deadline_strict=bool(action.deadline_strict),
            created_at=action.created_at
        )
        for action in actions
    ]


@router.get("/pending-count")
async def get_pending_count(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get count of pending actions for badge display."""
    await deadlines.expire_overdue(db, user_id=current_user.id)
    result = await db.execute(
        select(func.count(ParticipantAction.id))
        .where(ParticipantAction.user_id == current_user.id)
        .where(ParticipantAction.status == ActionStatus.PENDING.value)
    )
    count = result.scalar()
    return {"pending_count": count}


@router.post("/{action_id}/respond")
async def respond_to_action(
    action_id: int,
    data: ActionRespondRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Respond to an assigned action (confirm or decline)."""
    # Get action
    result = await db.execute(
        select(ParticipantAction).where(ParticipantAction.id == action_id)
    )
    action = result.scalar_one_or_none()

    if not action:
        raise HTTPException(status_code=404, detail="Action not found")

    # Verify ownership
    if action.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized")

    # Only pending actions can be answered (not answered, cancelled or expired)
    if action.status != ActionStatus.PENDING.value:
        raise HTTPException(status_code=409, detail="This action is no longer open")

    # An archived event's actions are closed, even if a row was left pending (#48)
    action_event = await db.get(Event, action.event_id) if action.event_id else None
    if action_event is not None and action_event.is_archived:
        raise HTTPException(status_code=409, detail="This event is over; the action is closed")

    # A strict deadline closes the action (#137). Lenient deadlines accept late answers.
    if deadlines.is_past_strict_deadline(action):
        action.status = ActionStatus.EXPIRED.value
        await db.commit()
        raise HTTPException(status_code=409, detail="The deadline for this action has passed")

    # Validate status
    if data.status not in [ActionStatus.CONFIRMED.value, ActionStatus.DECLINED.value]:
        raise HTTPException(status_code=400, detail="Invalid status")

    # A participant under 18 may attend in person only with their guardian
    from app.services import minor_service
    if (action.action_type == "in_person_attendance"
            and data.status == ActionStatus.CONFIRMED.value
            and current_user.is_minor
            and not await minor_service.guardian_attends_in_person(db, current_user)):
        raise HTTPException(status_code=400, detail=minor_service.IN_PERSON_MESSAGE)

    # Update action
    action.status = data.status
    action.responded_at = datetime.now(timezone.utc)
    action.response_note = data.response_note

    # Update related fields based on action type. current_user is loaded by
    # get_current_user in a different session than `db`, so changing it and
    # committing `db` didn't save anything: write the change through `db`.
    if action.action_type == "in_person_attendance" and data.status in (
        ActionStatus.CONFIRMED.value, ActionStatus.DECLINED.value
    ):
        await db.execute(
            update(User)
            .where(User.id == current_user.id)
            .values(confirmed_in_person=data.status == ActionStatus.CONFIRMED.value)
        )

    await db.commit()

    # A guardian who drops in-person attendance: their minors can't attend in person
    if (action.action_type == "in_person_attendance"
            and data.status == ActionStatus.DECLINED.value):
        event = await db.get(Event, action.event_id)
        if event is not None:
            await minor_service.guardian_left_in_person(db, current_user, event)

    # Audit log
    audit_service = AuditService(db)
    await audit_service.log(
        user_id=current_user.id,
        action="action_respond",
        resource_type="participant_action",
        resource_id=action_id,
        details={"message": f"Responded {data.status} to action: {action.title}"}
    )

    return {
        "success": True,
        "message": f"Action {data.status}"
    }
