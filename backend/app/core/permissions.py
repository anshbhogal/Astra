from collections import OrderedDict
import json
import uuid
from typing import Any, List, Optional
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.security import get_current_user, is_redis_available
from app.db.session import get_db
from app.models.canonical import G2Defect, G2RepairCandidate, G2RepairJob
from app.models.domain import (
    Project,
    ProjectMember,
    TestCase,
    TestSuite,
    User,
    UserRole,
)

_TASK_OWNERS_FALLBACK: "OrderedDict[str, dict]" = OrderedDict()
_BENCHMARK_OWNERS_FALLBACK: "OrderedDict[str, str]" = OrderedDict()
_OWNER_CACHE_MAX = 10000
_OWNER_TTL_SECONDS = 86400


def _effective_role_satisfies_min_role(effective_role: UserRole, min_role: UserRole) -> bool:
    if min_role == UserRole.ADMIN:
        return effective_role == UserRole.ADMIN
    if min_role == UserRole.DEVELOPER:
        return effective_role in (UserRole.ADMIN, UserRole.DEVELOPER)
    if min_role == UserRole.TESTER:
        return effective_role in (UserRole.ADMIN, UserRole.DEVELOPER, UserRole.TESTER)
    return True


async def _authorize_project_access(
    project_id: uuid.UUID,
    current_user: User,
    db: AsyncSession,
    min_role: Optional[UserRole] = None,
    allowed_roles: Optional[List[UserRole]] = None,
    non_member_status: int = status.HTTP_403_FORBIDDEN,
    require_owner_or_admin: bool = False,
) -> Project:
    stmt = (
        select(Project)
        .options(
            selectinload(Project.owner),
            selectinload(Project.members).selectinload(ProjectMember.user),
        )
        .where(Project.id == project_id, Project.is_deleted == False)
    )
    result = await db.execute(stmt)
    project = result.scalar_one_or_none()

    if not project:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Project with ID '{project_id}' not found.",
        )

    # Admin-required actions fail closed with 503 when Redis revocation state is unavailable.
    if min_role == UserRole.ADMIN:
        if not await is_redis_available():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Admin operations are temporarily unavailable while the session revocation store is offline.",
            )

    if current_user.role == UserRole.ADMIN:
        return project

    is_owner = project.owner_id == current_user.id
    membership = next((m for m in project.members if m.user_id == current_user.id), None)

    if not is_owner and not membership:
        detail = (
            "Resource not found."
            if non_member_status == status.HTTP_404_NOT_FOUND
            else "Access denied: You do not have permission to access this repository."
        )
        raise HTTPException(status_code=non_member_status, detail=detail)

    if require_owner_or_admin and not is_owner:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the project owner or an administrator can perform this operation.",
        )

    # Global role fallback applies ONLY to the project owner when no ProjectMember row overrides it.
    effective_role = membership.role if membership is not None else current_user.role

    if allowed_roles is not None and effective_role not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access denied: Role '{effective_role.value}' is not permitted for this operation.",
        )

    if min_role is not None and not _effective_role_satisfies_min_role(effective_role, min_role):
        if min_role == UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: Administrator role required.",
            )
        if effective_role == UserRole.VIEWER:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Viewer role is restricted to read-only access.",
            )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Access denied: Role '{effective_role.value}' cannot perform this operation.",
        )

    return project


async def get_project_or_403(
    project_id: uuid.UUID,
    current_user: User,
    db: AsyncSession,
    min_role: Optional[UserRole] = None,
    allowed_roles: Optional[List[UserRole]] = None,
) -> Project:
    """
    Centralized Project Authorization Helper.
    Evaluates min_role and allowed_roles strictly against project-level effective_role
    (global ADMIN retains global access; non-ADMIN owner falls back to user.role unless a membership overrides it).
    """
    return await _authorize_project_access(
        project_id=project_id,
        current_user=current_user,
        db=db,
        min_role=min_role,
        allowed_roles=allowed_roles,
        non_member_status=status.HTTP_403_FORBIDDEN,
    )


async def _resolve_child_project_id(db: AsyncSession, child: Any) -> Optional[uuid.UUID]:
    if isinstance(child, TestCase):
        res = await db.execute(select(TestSuite.project_id).where(TestSuite.id == child.suite_id))
        return res.scalar_one_or_none()
    if isinstance(child, G2RepairCandidate):
        res = await db.execute(select(G2RepairJob.project_id).where(G2RepairJob.id == child.repair_job_id))
        proj_id = res.scalar_one_or_none()
        if proj_id is None and getattr(child, "defect_id", None) is not None:
            res_def = await db.execute(select(G2Defect.project_id).where(G2Defect.id == child.defect_id))
            proj_id = res_def.scalar_one_or_none()
        return proj_id
    return getattr(child, "project_id", None)


async def get_owned_or_404(
    db: AsyncSession,
    model: Any,
    resource_id: uuid.UUID,
    current_user: User,
    min_role: Optional[UserRole] = None,
    allowed_roles: Optional[List[UserRole]] = None,
    expected_project_id: Optional[uuid.UUID] = None,
) -> Any:
    """
    Load a child resource by ID, resolve its owning project_id via FK chain,
    verify optional expected_project_id, and enforce project membership/role.
    Returns 404 (no existence leak) when missing, project-mismatched, or accessed cross-tenant;
    returns 403 when a project member lacks sufficient role; preserves 503 for ADMIN Redis outage.
    """
    res = await db.execute(select(model).where(model.id == resource_id))
    child = res.scalar_one_or_none()
    if not child:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{model.__name__} not found.",
        )

    project_id = await _resolve_child_project_id(db, child)
    if project_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{model.__name__} not found.",
        )

    if expected_project_id is not None and project_id != expected_project_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{model.__name__} not found.",
        )

    await _authorize_project_access(
        project_id=project_id,
        current_user=current_user,
        db=db,
        min_role=min_role,
        allowed_roles=allowed_roles,
        non_member_status=status.HTTP_404_NOT_FOUND,
    )
    return child


def require_project_access(
    min_role: Optional[UserRole] = None,
    allowed_roles: Optional[List[UserRole]] = None,
    require_owner_or_admin: bool = False,
):
    """FastAPI dependency enforcing project access before body/query validation."""

    async def _dep(
        project_id: uuid.UUID,
        db: AsyncSession = Depends(get_db),
        current_user: User = Depends(get_current_user),
    ) -> Project:
        return await _authorize_project_access(
            project_id=project_id,
            current_user=current_user,
            db=db,
            min_role=min_role,
            allowed_roles=allowed_roles,
            non_member_status=status.HTTP_403_FORBIDDEN,
            require_owner_or_admin=require_owner_or_admin,
        )

    return Depends(_dep)


def require_owned_resource(
    model: Any,
    id_param: str,
    min_role: Optional[UserRole] = None,
    allowed_roles: Optional[List[UserRole]] = None,
    match_project_id: bool = False,
):
    """FastAPI dependency enforcing child-resource ownership & role before body/query validation."""

    async def _dep(
        request: Request,
        db: AsyncSession = Depends(get_db),
        current_user: User = Depends(get_current_user),
    ) -> Any:
        raw_id = request.path_params.get(id_param)
        try:
            resource_uuid = uuid.UUID(str(raw_id))
        except (ValueError, TypeError):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"{model.__name__} not found.",
            )

        expected_proj: Optional[uuid.UUID] = None
        if match_project_id:
            raw_pid = request.path_params.get("project_id")
            try:
                expected_proj = uuid.UUID(str(raw_pid))
            except (ValueError, TypeError):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Project not found.",
                )
            # Enforce project-level 403/503 before disclosing child existence on explicit {project_id} routes
            await get_project_or_403(
                project_id=expected_proj,
                current_user=current_user,
                db=db,
                min_role=min_role,
                allowed_roles=allowed_roles,
            )

        return await get_owned_or_404(
            db=db,
            model=model,
            resource_id=resource_uuid,
            current_user=current_user,
            min_role=min_role,
            allowed_roles=allowed_roles,
            expected_project_id=expected_proj,
        )

    return Depends(_dep)


def _remember_lru(cache: OrderedDict, key: str, value: Any) -> None:
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > _OWNER_CACHE_MAX:
        cache.popitem(last=False)


async def record_task_owner(
    task_id: str,
    owner_id: Optional[uuid.UUID] = None,
    project_id: Optional[uuid.UUID] = None,
) -> None:
    """Persist Celery task owner/project ownership in Redis (with bounded in-process fallback)."""
    import app.core.security as security_mod

    payload = {
        "owner_id": str(owner_id) if owner_id else None,
        "project_id": str(project_id) if project_id else None,
    }
    _remember_lru(_TASK_OWNERS_FALLBACK, str(task_id), payload)

    redis = await security_mod.get_redis_client()
    if redis is not None:
        try:
            await redis.set(f"task_owner:{task_id}", json.dumps(payload), ex=_OWNER_TTL_SECONDS)
        except Exception:
            security_mod._redis_client = None


async def verify_task_access(
    task_id: str,
    current_user: User,
    db: AsyncSession,
) -> None:
    """Enforce ownership/project membership before disclosing Celery task state/results."""
    if current_user.role == UserRole.ADMIN:
        return

    import app.core.security as security_mod

    meta = None
    redis = await security_mod.get_redis_client()
    if redis is not None:
        try:
            raw = await redis.get(f"task_owner:{task_id}")
            if raw:
                meta = json.loads(raw)
        except Exception:
            security_mod._redis_client = None

    if meta is None:
        meta = _TASK_OWNERS_FALLBACK.get(str(task_id))

    if not meta:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")

    proj_id_str = meta.get("project_id")
    if proj_id_str:
        try:
            proj_uuid = uuid.UUID(proj_id_str)
        except (ValueError, TypeError):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")
        await _authorize_project_access(
            project_id=proj_uuid,
            current_user=current_user,
            db=db,
            non_member_status=status.HTTP_404_NOT_FOUND,
        )
        return

    if meta.get("owner_id") != str(current_user.id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")


async def record_benchmark_run_owner(run_id: uuid.UUID, owner_id: uuid.UUID) -> None:
    """Record creator ownership for a BenchmarkRunModel (Redis + bounded in-process fallback)."""
    import app.core.security as security_mod

    key = str(run_id)
    val = str(owner_id)
    _remember_lru(_BENCHMARK_OWNERS_FALLBACK, key, val)

    redis = await security_mod.get_redis_client()
    if redis is not None:
        try:
            await redis.set(f"benchmark_run_owner:{key}", val, ex=_OWNER_TTL_SECONDS)
        except Exception:
            security_mod._redis_client = None


async def verify_benchmark_run_access(run_id: uuid.UUID, current_user: User) -> None:
    """Restrict BenchmarkRunModel details to creator or global ADMIN (404 otherwise)."""
    if current_user.role == UserRole.ADMIN:
        return

    import app.core.security as security_mod

    key = str(run_id)
    owner_id = None
    redis = await security_mod.get_redis_client()
    if redis is not None:
        try:
            owner_id = await redis.get(f"benchmark_run_owner:{key}")
        except Exception:
            security_mod._redis_client = None

    if owner_id is None:
        owner_id = _BENCHMARK_OWNERS_FALLBACK.get(key)

    if owner_id != str(current_user.id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Benchmark run not found.")
