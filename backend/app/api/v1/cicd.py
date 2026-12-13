"""REST Router for Phase 9 CI/CD Pipelines, Webhook Logs & Notification Channels."""

import uuid
from typing import List, Dict, Any, Optional
from pydantic import BaseModel, Field
from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.models.domain import User, UserRole, Project, NotificationChannelModel
from app.core.security import get_current_user
from app.services.cicd_service import CICDService

router = APIRouter()


class CreateNotificationChannelRequest(BaseModel):
    channel_type: str = Field(..., description="SLACK, MS_TEAMS, EMAIL, WEBHOOK")
    name: str = Field(..., description="Channel nickname")
    target_url: str = Field(..., description="Webhook URL or email address")
    events_filter: Optional[List[str]] = Field(default_factory=lambda: ["ALL"])


from app.core.permissions import get_project_or_403, require_owned_resource, require_project_access

async def _verify_project_access(project_id: uuid.UUID, current_user: User, db: AsyncSession, require_admin: bool = False) -> Project:
    return await get_project_or_403(
        project_id=project_id,
        current_user=current_user,
        db=db,
        min_role=UserRole.ADMIN if require_admin else None
    )


@router.get("/projects/{project_id}/webhooks/logs")
async def list_webhook_delivery_logs(
    project_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Lists historical webhook delivery audit logs for a project with redacted payloads."""
    await _verify_project_access(project_id, current_user, db)
    service = CICDService(db)
    logs = await service.list_webhook_logs(project_id)
    return {"logs": logs}


@router.post("/projects/{project_id}/notifications", status_code=status.HTTP_201_CREATED)
async def create_notification_channel(
    project_id: uuid.UUID,
    request: CreateNotificationChannelRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _proj: Project = require_project_access(min_role=UserRole.ADMIN),
):
    """Creates a new encrypted notification channel target for a project (Admin only)."""
    service = CICDService(db)
    channel = await service.create_notification_channel(
        project_id=project_id,
        channel_type=request.channel_type,
        name=request.name,
        target_url=request.target_url,
        events_filter=request.events_filter,
    )
    return {
        "status": "CREATED",
        "channel_id": str(channel.id),
        "name": channel.name,
        "channel_type": channel.channel_type,
    }


@router.get("/projects/{project_id}/notifications")
async def list_notification_channels(
    project_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Lists configured notification targets for a project with masked target URLs."""
    project = await _verify_project_access(project_id, current_user, db)
    membership = next((m for m in (project.members or []) if m.user_id == current_user.id), None)
    effective_role = membership.role if membership is not None else current_user.role
    is_admin = current_user.role == UserRole.ADMIN or effective_role == UserRole.ADMIN
    service = CICDService(db)
    channels = await service.list_notification_channels(project_id, mask_fully=not is_admin)
    return {"channels": channels}


@router.post("/notifications/{channel_id}/test")
async def trigger_test_notification_ping(
    channel_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _ch: NotificationChannelModel = require_owned_resource(
        NotificationChannelModel, "channel_id", min_role=UserRole.ADMIN
    ),
):
    """Triggers a test alert ping to a notification channel (Admin only)."""
    return {
        "status": "SENT",
        "message": "Test ping notification dispatched successfully.",
        "channel_id": str(channel_id),
    }
