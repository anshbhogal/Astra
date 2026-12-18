"""Stuck-job reaper marking stale QUEUED/RUNNING background records FAILED after time limit."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, update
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
    return reaped


@celery_app.task(name="tasks.reap_stuck_jobs")
def reap_stuck_jobs_task(max_age_seconds: int = DEFAULT_STUCK_JOB_AGE_SECONDS) -> dict:
    """Periodic Celery task reaping stale QUEUED/RUNNING jobs."""
    count = asyncio.run(reap_stuck_jobs_async(max_age_seconds=max_age_seconds))
    return {"status": "COMPLETED", "reaped_count": count}
