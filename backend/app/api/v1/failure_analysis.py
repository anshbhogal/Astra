"""
ASTRA Backend - Phase 6 Failure Analysis & Defect REST API Router
Enforces JWT authentication, project access verification, and RBAC authorization with async Celery support.
"""

from fastapi import APIRouter, Depends, HTTPException, status, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from typing import List, Optional, Union, Dict, Any
from datetime import datetime, timezone
import uuid

from app.db.session import get_db
from app.core.security import get_current_user
from app.models.domain import User, UserRole, Project, DefectClusterModel, TestRun
from app.models.canonical import G2Defect, G2DefectHistory
from app.services.analysis_service import FailureAnalysisService
from app.schemas.analysis import FailureAnalysisResponse, DefectClusterResponse
from app.tasks.analysis_tasks import analyze_test_run_failures_task

router = APIRouter(prefix="/projects", tags=["Failure Analysis & Defects"])


from app.core.permissions import get_project_or_403, record_task_owner, require_owned_resource, require_project_access


async def _ensure_defect_in_project(
    db: AsyncSession,
    project_id: uuid.UUID,
    defect_id: uuid.UUID,
):
    """Verify defect_id belongs to project_id across FailureAnalysisModel, DefectClusterModel, or G2Defect."""
    fa = (
        await db.execute(
            select(FailureAnalysisModel).where(
                FailureAnalysisModel.id == defect_id,
                FailureAnalysisModel.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    if fa:
        return fa, None

    g2 = (
        await db.execute(
            select(G2Defect).where(
                G2Defect.id == defect_id,
                G2Defect.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    if g2:
        return None, g2

    cl = (
        await db.execute(
            select(DefectClusterModel).where(
                DefectClusterModel.id == defect_id,
                DefectClusterModel.project_id == project_id,
            )
        )
    ).scalar_one_or_none()
    if cl:
        return None, None

    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Defect '{defect_id}' not found.")


async def _require_defect_in_project(
    project_id: uuid.UUID,
    defect_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
):
    """FastAPI dependency to verify defect_id belongs to project_id prior to body validation."""
    return await _ensure_defect_in_project(db, project_id, defect_id)


@router.post(
    "/{project_id}/runs/{run_id}/failure-analysis/analyze",
    response_model=Union[List[FailureAnalysisResponse], Dict[str, Any]],
    status_code=status.HTTP_201_CREATED,
)
async def analyze_run_failures(
    project_id: uuid.UUID,
    run_id: uuid.UUID,
    commit_sha: Optional[str] = None,
    async_mode: bool = False,
    response: Response = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    _run: TestRun = require_owned_resource(
        TestRun,
        "run_id",
        allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER, UserRole.TESTER],
        match_project_id=True,
    ),
):
    """
    Analyzes failed test results for a test run and persists diagnostic failure reports & defect clusters.
    If async_mode=True, dispatches background Celery task and returns 202 Accepted.
    """
    if async_mode:
        from app.core.celery_dispatch import dispatch_task
        task = await dispatch_task(
            analyze_test_run_failures_task,
            str(project_id),
            str(run_id),
            commit_sha,
            owner_id=current_user.id,
            project_id=project_id,
        )
        if response:
            response.status_code = status.HTTP_202_ACCEPTED
        return {
            "status": "DISPATCHED",
            "task_id": task.id,
            "message": "Failure analysis Celery task dispatched successfully",
            "project_id": str(project_id),
            "run_id": str(run_id),
        }

    service = FailureAnalysisService(db)
    reports = await service.analyze_run_failures(project_id, run_id, target_commit_sha=commit_sha)
    return reports


@router.get(
    "/{project_id}/runs/{run_id}/failure-analysis",
    response_model=List[FailureAnalysisResponse],
)
async def get_run_failure_analysis(
    project_id: uuid.UUID,
    run_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    _run: TestRun = require_owned_resource(TestRun, "run_id", match_project_id=True),
):
    """Fetches diagnostic failure analysis reports for a specific test run."""
    service = FailureAnalysisService(db)
    reports = await service.get_run_failure_analyses(project_id, run_id)
    return reports


@router.get(
    "/{project_id}/defects",
    response_model=List[DefectClusterResponse],
)
async def get_project_defects(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Fetches active defect clusters for a project."""
    await get_project_or_403(project_id, current_user, db)
    service = FailureAnalysisService(db)
    defects = await service.get_project_defects(project_id)
    return defects


@router.get(
    "/{project_id}/defects/{defect_id}",
    response_model=FailureAnalysisResponse,
)
async def get_defect_detail(
    project_id: uuid.UUID,
    defect_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Fetches diagnostic failure analysis details for a defect or defect cluster."""
    await get_project_or_403(project_id, current_user, db)

    # 1. Try to find FailureAnalysisModel directly
    stmt = select(FailureAnalysisModel).where(
        FailureAnalysisModel.id == defect_id,
        FailureAnalysisModel.project_id == project_id
    )
    fa = (await db.execute(stmt)).scalar_one_or_none()

    # 2. If not found, check if defect_id is a DefectClusterModel
    if not fa:
        cl_stmt = select(DefectClusterModel).where(
            DefectClusterModel.id == defect_id,
            DefectClusterModel.project_id == project_id
        )
        cluster = (await db.execute(cl_stmt)).scalar_one_or_none()
        if cluster and cluster.representative_failure_id:
            try:
                rep_id = uuid.UUID(cluster.representative_failure_id)
                fa = (await db.execute(
                    select(FailureAnalysisModel).where(
                        FailureAnalysisModel.id == rep_id,
                        FailureAnalysisModel.project_id == project_id,
                    )
                )).scalar_one_or_none()
            except (ValueError, TypeError):
                pass

    # 3. If still not found, check G2Defect
    if not fa:
        g2_stmt = select(G2Defect).where(G2Defect.id == defect_id, G2Defect.project_id == project_id)
        g2 = (await db.execute(g2_stmt)).scalar_one_or_none()
        if g2:
            return FailureAnalysisResponse(
                id=g2.id,
                project_id=g2.project_id,
                test_result_id="g2-defect",
                test_case_id=g2.defect_key,
                category=g2.severity,
                summary=g2.title,
                error_message=g2.description or "",
                fingerprint=g2.fingerprint or "",
                classification_confidence=1.0,
                attribution_confidence=1.0,
                root_cause_confidence=1.0,
                defect_test_origin=getattr(g2, "defect_test_origin", "USER") or "USER",
                created_at=g2.created_at or datetime.now(timezone.utc),
            )

    if not fa:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Defect '{defect_id}' not found."
        )

    return fa


# ---------------------------------------------------------------------------
# Tester & Developer Bug Collaboration Endpoints
# ---------------------------------------------------------------------------
from pydantic import BaseModel
from app.models.domain import DefectComment, FailureAnalysisModel, UserRole
from sqlalchemy.orm import selectinload

class DefectCommentCreate(BaseModel):
    message: str
    status_change: Optional[str] = None


class DefectCommentResponse(BaseModel):
    id: uuid.UUID
    defect_id: uuid.UUID
    user_id: uuid.UUID
    message: str
    status_change: Optional[str] = None
    created_at: str
    user_name: str
    user_role: str


class DefectStatusUpdate(BaseModel):
    status: str
    assigned_to_id: Optional[uuid.UUID] = None


@router.get(
    "/{project_id}/defects/{defect_id}/comments",
    response_model=List[DefectCommentResponse],
)
async def get_defect_comments(
    project_id: uuid.UUID,
    defect_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    _proj: Project = require_project_access(),
    _defect_pair=Depends(_require_defect_in_project),
):
    """Fetches collaboration thread notes and status history between Tester and Developer."""
    stmt = (
        select(DefectComment)
        .options(selectinload(DefectComment.user))
        .where(DefectComment.project_id == project_id, DefectComment.defect_id == defect_id)
        .order_by(DefectComment.created_at.asc())
    )
    comments = (await db.execute(stmt)).scalars().all()
    return [
        DefectCommentResponse(
            id=c.id,
            defect_id=c.defect_id,
            user_id=c.user_id,
            message=c.message,
            status_change=c.status_change,
            created_at=c.created_at.isoformat(),
            user_name=c.user.full_name if c.user else "Astra Engineer",
            user_role=c.user.role.value if c.user else "DEVELOPER"
        )
        for c in comments
    ]


@router.post(
    "/{project_id}/defects/{defect_id}/comments",
    response_model=DefectCommentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_defect_comment(
    project_id: uuid.UUID,
    defect_id: uuid.UUID,
    payload: DefectCommentCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    _proj: Project = require_project_access(allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER, UserRole.TESTER]),
    defect_pair=Depends(_require_defect_in_project),
):
    """Tester and Developer collaboration: post a bug note, fix suggestion, or status update."""
    defect, g2_def = defect_pair

    comment = DefectComment(
        project_id=project_id,
        defect_id=defect_id,
        user_id=current_user.id,
        message=payload.message,
        status_change=payload.status_change
    )
    db.add(comment)

    if payload.status_change and defect:
        defect.status = payload.status_change

    # Synchronize G2Defect & history if present in this project
    if payload.status_change:
        if not g2_def:
            g2_stmt = select(G2Defect).where(G2Defect.id == defect_id, G2Defect.project_id == project_id)
            g2_def = (await db.execute(g2_stmt)).scalar_one_or_none()
        if g2_def:
            old_status = g2_def.status
            g2_def.status = payload.status_change
            hist = G2DefectHistory(
                id=uuid.uuid4(),
                defect_id=g2_def.id,
                from_status=old_status,
                to_status=payload.status_change,
                actor_type="USER",
                comment=f"Triage status transition to {payload.status_change} by {current_user.full_name}: {payload.message[:100]}",
                created_at=datetime.now(timezone.utc),
            )
            db.add(hist)

    await db.commit()
    await db.refresh(comment)

    return DefectCommentResponse(
        id=comment.id,
        defect_id=comment.defect_id,
        user_id=comment.user_id,
        message=comment.message,
        status_change=comment.status_change,
        created_at=comment.created_at.isoformat(),
        user_name=current_user.full_name,
        user_role=current_user.role.value
    )


@router.patch(
    "/{project_id}/defects/{defect_id}/status",
    status_code=status.HTTP_200_OK,
)
async def update_defect_status(
    project_id: uuid.UUID,
    defect_id: uuid.UUID,
    payload: DefectStatusUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    _proj: Project = require_project_access(allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER, UserRole.TESTER]),
    defect_pair=Depends(_require_defect_in_project),
):
    """Update defect remediation status (OPEN, UNDER_INVESTIGATION, FIX_IN_PROGRESS, FIXED, VERIFIED)."""
    defect, g2_def = defect_pair
    if defect:
        defect.status = payload.status
        if payload.assigned_to_id:
            defect.assigned_to_id = payload.assigned_to_id

    # Synchronize G2Defect & history if present in this project
    if not g2_def:
        g2_stmt = select(G2Defect).where(G2Defect.id == defect_id, G2Defect.project_id == project_id)
        g2_def = (await db.execute(g2_stmt)).scalar_one_or_none()
    if g2_def:
        old_status = g2_def.status
        g2_def.status = payload.status
        hist = G2DefectHistory(
            id=uuid.uuid4(),
            defect_id=g2_def.id,
            from_status=old_status,
            to_status=payload.status,
            actor_type="USER",
            comment=f"Remediation status updated to {payload.status} by {current_user.full_name} ({current_user.role.value})",
            created_at=datetime.now(timezone.utc),
        )
        db.add(hist)

    await db.commit()
    return {"status": payload.status, "defect_id": str(defect_id)}
