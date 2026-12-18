import time
import uuid
import asyncio
import logging
from datetime import datetime, timezone
from typing import Dict, Any, Optional

from app.core.celery_app import celery_app
from app.models.domain import (
    TestRun, TestCase, TestResult, TestRunStatus, TestOutcome, TestType
)
from sqlalchemy import select, update

logger = logging.getLogger("astra.execution_tasks")

from engine.models.test_spec import TestSpecification
from engine.models.target_env import EnvironmentType, TargetEnvironmentConfig
from engine.executor.health_checker import HealthChecker
from engine.executor.httpx_runner import HTTPXTestRunner


def utc_now():
    return datetime.now(timezone.utc)


from app.core.config import settings
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker


async def execute_test_run_pipeline(
    test_run_id_str: str,
    session_factory: Optional[Any] = None,
) -> None:
    test_run_id = uuid.UUID(test_run_id_str)

    if session_factory is None:
        task_engine = create_async_engine(settings.DATABASE_URL, echo=False)
        TaskSessionLocal = async_sessionmaker(bind=task_engine, class_=AsyncSession, expire_on_commit=False)
    else:
        task_engine = None
        TaskSessionLocal = session_factory

    try:
        async with TaskSessionLocal() as db:
            claim_stmt = (
                update(TestRun)
                .where(TestRun.id == test_run_id, TestRun.status == TestRunStatus.PENDING)
                .values(status=TestRunStatus.RUNNING, started_at=utc_now())
            )
            claim_res = await db.execute(claim_stmt)
            if (claim_res.rowcount or 0) == 0:
                existing = (
                    await db.execute(select(TestRun).where(TestRun.id == test_run_id))
                ).scalar_one_or_none()
                if existing and existing.status in (TestRunStatus.STARTING, TestRunStatus.RUNNING):
                    lost_res = await db.execute(
                        update(TestRun)
                        .where(
                            TestRun.id == test_run_id,
                            TestRun.status.in_([TestRunStatus.STARTING, TestRunStatus.RUNNING]),
                        )
                        .values(
                            status=TestRunStatus.FAILED,
                            error_message="worker lost: redelivered task aborted while test run was already RUNNING",
                            completed_at=utc_now(),
                        )
                    )
                    if (lost_res.rowcount or 0) > 0:
                        await db.commit()
                    logger.warning("TestRun %s marked FAILED (worker lost) on redelivery.", test_run_id)
                else:
                    status_val = getattr(getattr(existing, "status", None), "value", "NOT_FOUND")
                    await db.rollback()
                    logger.info(
                        "Skipping TestRun %s (status=%s; claim rowcount=0).",
                        test_run_id,
                        status_val,
                    )
                return

            await db.commit()
            run = (await db.execute(select(TestRun).where(TestRun.id == test_run_id))).scalar_one_or_none()
            if not run:
                return

            try:
                # Stage 1: EXECUTION
                env_config = TargetEnvironmentConfig.from_dict(run.target_environment or {})
                import os
                import socket
                from urllib.parse import urlparse

                if env_config.environment_type == EnvironmentType.LOCAL_SANDBOX and (os.path.exists("/.dockerenv") or os.environ.get("CELERY_BROKER_URL")):
                    parsed_url = urlparse(env_config.base_url)
                    hostname = parsed_url.hostname or ""
                    if hostname in ["localhost", "127.0.0.1"]:
                        target_port = parsed_url.port or 80
                        # Probe if the target port is active inside the backend container (where Astra sandbox servers run)
                        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                        s.settimeout(0.3)
                        is_on_backend = False
                        try:
                            s.connect(("backend", target_port))
                            is_on_backend = True
                        except Exception:
                            is_on_backend = False
                        finally:
                            s.close()

                        if is_on_backend:
                            env_config.base_url = env_config.base_url.replace(hostname, "backend")
                        else:
                            env_config.base_url = env_config.base_url.replace(hostname, "host.docker.internal")


                # Stage 2: Pre-flight Liveness Health Check
                is_healthy, health_msg = await HealthChecker.check_health(env_config)
                if not is_healthy:
                    run.status = TestRunStatus.ENVIRONMENT_ERROR
                    run.error_message = f"Pre-flight Health Check Failed: {health_msg}"
                    run.completed_at = utc_now()
                    await db.commit()
                    return

                # Stage 3: Fetch TestCases for Suite
                stmt_cases = (
                    select(TestCase)
                    .where(TestCase.suite_id == run.suite_id)
                    .order_by(TestCase.execution_order.asc())
                )
                cases = (await db.execute(stmt_cases)).scalars().all()

                run.status = TestRunStatus.RUNNING
                run.total_tests = len(cases)
                await db.commit()

                start_time = time.perf_counter()
                passed_count = 0
                failed_count = 0
                error_count = 0

                # Import redis client for cooperative cancellation check
                import redis.asyncio as aioredis
                r = aioredis.from_url(settings.REDIS_URL)

                for idx, tc in enumerate(cases):
                    # Cooperative Cancellation Check
                    is_cancelled = await r.get(f"cancel_test_run:{run.id}")
                    if is_cancelled:
                        env_meta = dict(run.target_environment or {})
                        env_meta.pop("current_test", None)
                        run.target_environment = env_meta
                        run.status = TestRunStatus.CANCELLED
                        run.error_message = "Test run cancelled by user."
                        run.completed_at = utc_now()
                        await db.commit()
                        await r.aclose()
                        return

                    spec_dict = tc.specification or {}
                    spec = TestSpecification.from_dict(spec_dict)

                    # Record current running test step for real-time frontend telemetry
                    env_meta = dict(run.target_environment or {})
                    env_meta["current_test"] = {
                        "index": idx + 1,
                        "total": len(cases),
                        "name": tc.name or f"{spec.method} {spec.path}",
                        "method": spec.method,
                        "path": spec.path
                    }
                    run.target_environment = env_meta
                    await db.commit()

                    # Execute HTTP Spec
                    res_dict = await HTTPXTestRunner.run_spec(spec, env_config)

                    # Small execution pace so real-time telemetry is visible in frontend UI
                    await asyncio.sleep(0.06)

                    outcome_str = res_dict["outcome"]
                    if outcome_str == TestOutcome.PASS.value:
                        passed_count += 1
                    elif outcome_str == TestOutcome.FAIL.value:
                        failed_count += 1
                    else:
                        error_count += 1

                    t_type = tc.test_type if isinstance(tc.test_type, TestType) else TestType(tc.test_type)
                    t_outcome = TestOutcome(outcome_str) if isinstance(outcome_str, str) else outcome_str

                    # Create TestResult DB entity
                    db_result = TestResult(
                        test_run_id=run.id,
                        test_case_id=tc.id,
                        endpoint=spec.path,
                        method=spec.method,
                        test_type=t_type,
                        outcome=t_outcome,
                        status_code=res_dict.get("status_code"),
                        request_data=res_dict.get("request_data", {}),
                        response_data=res_dict.get("response_data"),
                        response_body_truncated=res_dict.get("response_body_truncated", False),
                        execution_time_ms=res_dict.get("execution_time_ms", 0.0),
                        assertion_failures=res_dict.get("assertion_failures", []),
                        error_message=res_dict.get("error_message")
                    )
                    db.add(db_result)

                    # Update running counters
                    run.passed_tests = passed_count
                    run.failed_tests = failed_count
                    run.error_tests = error_count
                    run.duration_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
                    await db.commit()

                await r.aclose()

                # Finish Test Run
                env_meta = dict(run.target_environment or {})
                env_meta.pop("current_test", None)
                run.target_environment = env_meta
                run.duration_ms = round((time.perf_counter() - start_time) * 1000.0, 2)
                run.completed_at = utc_now()
                if failed_count > 0 or error_count > 0:
                    run.status = TestRunStatus.FAILED
                else:
                    run.status = TestRunStatus.COMPLETED
                await db.commit()

            except Exception as e:
                env_meta = dict(run.target_environment or {})
                env_meta.pop("current_test", None)
                run.target_environment = env_meta
                run.status = TestRunStatus.FAILED
                run.error_message = str(e)
                run.completed_at = utc_now()
                await db.commit()
    finally:
        if task_engine is not None:
            await task_engine.dispose()


@celery_app.task(name="tasks.run_test_suite_execution_task")
def run_test_suite_execution_task(test_run_id_str: str) -> Dict[str, Any]:
    asyncio.run(execute_test_run_pipeline(test_run_id_str))
    return {"test_run_id": test_run_id_str, "status": "FINISHED"}
