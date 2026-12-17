"""Stuck-job reaper marking stale QUEUED/RUNNING background records FAILED after time limit."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.celery_app import celery_app
from app.db.session import async_session_factory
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

DEFAULT_STUCK_JOB_AGE_SECONDS = 900


async def reap_stuck_jobs_async(
    db: Optional[AsyncSession] = None,
    max_age_seconds: int = DEFAULT_STUCK_JOB_AGE_SECONDS,
) -> int:
    """Mark stale QUEUED/RUNNING background job rows older than max_age_seconds as FAILED."""
    owns_session = db is None
    if db is None:
        async with async_session_factory() as session:
            return await reap_stuck_jobs_async(db=session, max_age_seconds=max_age_seconds)

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=max_age_seconds)
    msg = f"Marked FAILED by stuck-job reaper (exceeded task_time_limit={max_age_seconds}s)."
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
