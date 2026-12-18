"""Stuck-job reaper marking stale QUEUED/RUNNING background records FAILED after time limit."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import stat
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.celery_app import celery_app
from app.core.config import settings
from app.models.domain import (
    AnalysisStatus,
    CIPipelineRunModel,
    CIPipelineStatus,
    GenerationJob,
    GenerationJobStatus,
    ProjectAnalysis,
    RegressionAnalysisModel,
    RegressionAnalysisStatus,
    TestRun,
    TestRunStatus,
)

TASK_TIME_LIMIT_SECONDS = 900
STUCK_JOB_GRACE_SECONDS = 60
DEFAULT_STUCK_JOB_AGE_SECONDS = TASK_TIME_LIMIT_SECONDS + STUCK_JOB_GRACE_SECONDS
DEFAULT_WORKSPACES_DIR = "/app/workspaces"

logger = logging.getLogger("astra.reaper")


def _safe_rmtree_workspace(target: Path, workspaces_root: Path) -> None:
    """Recursively remove a stale workspace directory without following symlinks."""
    resolved_root = Path(os.path.realpath(str(workspaces_root)))
    if target.is_symlink():
        return
    resolved_target = Path(os.path.realpath(str(target)))
    if resolved_target == resolved_root or resolved_target.parent != resolved_root:
        return

    def _handle_readonly(func, path, _exc_info):
        try:
            if os.path.islink(path):
                return
            st_mode = os.lstat(path).st_mode
            if stat.S_ISDIR(st_mode):
                os.chmod(path, stat.S_IMODE(st_mode) | 0o700)
            else:
                os.chmod(path, stat.S_IMODE(st_mode) | 0o600)
            func(path)
        except OSError:
            pass

    shutil.rmtree(resolved_target, onerror=_handle_readonly)


async def reap_orphan_workspace_dirs_async(
    db: AsyncSession,
    *,
    max_age_seconds: int = DEFAULT_STUCK_JOB_AGE_SECONDS,
    workspaces_dir: Optional[str] = None,
) -> int:
    """Delete /app/workspaces/{analysis_id} directories older than max_age_seconds without a RUNNING row."""
    root = Path(workspaces_dir or os.environ.get("ASTRA_WORKSPACES_DIR", DEFAULT_WORKSPACES_DIR))
    if not root.exists() or root.is_symlink() or not root.is_dir():
        return 0

    running_rows = (
        await db.execute(select(ProjectAnalysis.id).where(ProjectAnalysis.status == AnalysisStatus.RUNNING))
    ).all()
    running_ids = {row[0] for row in running_rows}

    cutoff_ts = (datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds)).timestamp()
    removed = 0
    for entry in root.iterdir():
        try:
            if entry.is_symlink() or not entry.is_dir():
                continue
            analysis_uuid = uuid.UUID(entry.name)
        except (ValueError, OSError):
            continue

        if analysis_uuid in running_ids:
            continue

        try:
            st = entry.lstat()
        except OSError:
            continue
        if st.st_mtime >= cutoff_ts:
            continue

        _safe_rmtree_workspace(entry, root)
        if not entry.exists():
            removed += 1
            logger.info("Reaped stale orphan workspace directory %s", entry)
    return removed


async def reap_stuck_jobs_async(
    db: Optional[AsyncSession] = None,
    max_age_seconds: int = DEFAULT_STUCK_JOB_AGE_SECONDS,
) -> int:
    """Mark stale QUEUED/RUNNING background job rows older than max_age_seconds as FAILED.

    Uses ``started_at`` (falling back to ``created_at`` when NULL or absent) plus 60s grace
    beyond ``task_time_limit`` (900s + 60s = 960s default).
    """
    owns_session = db is None
    if db is None:
        task_engine = create_async_engine(settings.DATABASE_URL, echo=False, poolclass=NullPool)
        TaskSessionLocal = async_sessionmaker(bind=task_engine, class_=AsyncSession, expire_on_commit=False)
        try:
            async with TaskSessionLocal() as session:
                return await reap_stuck_jobs_async(db=session, max_age_seconds=max_age_seconds)
        finally:
            await task_engine.dispose()

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=max_age_seconds)
    msg = (
        f"Marked FAILED by stuck-job reaper "
        f"(exceeded task_time_limit={TASK_TIME_LIMIT_SECONDS}s + {STUCK_JOB_GRACE_SECONDS}s grace)."
    )
    reaped = 0

    specs = [
        (
            ProjectAnalysis,
            [AnalysisStatus.QUEUED, AnalysisStatus.RUNNING],
            AnalysisStatus.FAILED,
            ProjectAnalysis.started_at,
        ),
        (
            TestRun,
            [TestRunStatus.PENDING, TestRunStatus.STARTING, TestRunStatus.RUNNING],
            TestRunStatus.FAILED,
            TestRun.started_at,
        ),
        (
            GenerationJob,
            [GenerationJobStatus.PENDING, GenerationJobStatus.RUNNING],
            GenerationJobStatus.FAILED,
            GenerationJob.created_at,
        ),
        (
            RegressionAnalysisModel,
            [RegressionAnalysisStatus.QUEUED, RegressionAnalysisStatus.ANALYZING],
            RegressionAnalysisStatus.FAILED,
            RegressionAnalysisModel.created_at,
        ),
    ]

    for model_cls, active_statuses, failed_status, ts_col in specs:
        age_expr = func.coalesce(ts_col, model_cls.created_at)
        values_map = {"status": failed_status}
        if hasattr(model_cls, "error_message"):
            values_map["error_message"] = msg
        if hasattr(model_cls, "completed_at"):
            values_map["completed_at"] = now
        stmt = (
            update(model_cls)
            .where(model_cls.status.in_(active_statuses), age_expr < cutoff)
            .values(**values_map)
        )
        res = await db.execute(stmt)
        reaped += int(res.rowcount or 0)

    ci_active = [
        CIPipelineStatus.QUEUED,
        CIPipelineStatus.VALIDATING,
        CIPipelineStatus.ANALYZING,
        CIPipelineStatus.SELECTING,
        CIPipelineStatus.EXECUTING,
        CIPipelineStatus.EVALUATING,
        CIPipelineStatus.REPORTING,
    ]
    ci_res = await db.execute(
        update(CIPipelineRunModel)
        .where(
            CIPipelineRunModel.pipeline_status.in_(ci_active),
            CIPipelineRunModel.created_at < cutoff,
        )
        .values(
            pipeline_status=CIPipelineStatus.FAILED,
            failure_reason=msg,
            completed_at=now,
        )
    )
    reaped += int(ci_res.rowcount or 0)

    if owns_session or reaped > 0:
        await db.commit()

    reaped += await reap_orphan_workspace_dirs_async(db, max_age_seconds=max_age_seconds)
    return reaped


@celery_app.task(name="tasks.reap_stuck_jobs")
def reap_stuck_jobs_task(max_age_seconds: int = DEFAULT_STUCK_JOB_AGE_SECONDS) -> dict:
    """Periodic Celery task reaping stale QUEUED/RUNNING jobs."""
    count = asyncio.run(reap_stuck_jobs_async(max_age_seconds=max_age_seconds))
    return {"status": "COMPLETED", "reaped_count": count}
