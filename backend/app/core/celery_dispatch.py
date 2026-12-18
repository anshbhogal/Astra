"""Shared Celery task dispatch helper with fast broker failure handling."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any, Optional

import kombu.exceptions
import redis.exceptions
from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.security as _security_mod
from app.core.permissions import record_task_owner

logger = logging.getLogger("astra.celery_dispatch")

TRANSIENT_QUEUE_ERRORS = (
    kombu.exceptions.OperationalError,
    redis.exceptions.ConnectionError,
    redis.exceptions.TimeoutError,
    asyncio.TimeoutError,
    ConnectionError,
    TimeoutError,
)


async def dispatch_task(
    celery_task: Any,
    *args: Any,
    db: Optional[AsyncSession] = None,
    record: Any = None,
    failed_status: Any = None,
    status_field: str = "status",
    error_field: str = "error_message",
    owner_id: Optional[uuid.UUID] = None,
    project_id: Optional[uuid.UUID] = None,
    **kwargs: Any,
) -> Any:
    """Enqueue a Celery task cleanly, failing fast with HTTP 503 only on transient broker/timeout errors.

    On transient broker unavailability/timeouts, trips the Redis circuit breaker and marks the
    associated DB record FAILED with ``queue unavailable``. Non-connection errors are re-raised so
    FastAPI returns HTTP 500 with a request_id.
    """
    try:
        if time.monotonic() < _security_mod._redis_circuit_open_until:
            raise redis.exceptions.ConnectionError("Redis circuit breaker is open")
        delay_fn = getattr(celery_task, "delay", None)
        if callable(delay_fn):
            task = await asyncio.wait_for(
                asyncio.to_thread(delay_fn, *args, **kwargs),
                timeout=4.0,
            )
        else:
            task = await asyncio.wait_for(
                asyncio.to_thread(celery_task.apply_async, args=args, kwargs=kwargs, retry=False),
                timeout=4.0,
            )
    except TRANSIENT_QUEUE_ERRORS as exc:
        _security_mod.trip_redis_circuit()
        logger.error("Celery broker unavailable while dispatching %s: %s", getattr(celery_task, "name", celery_task), exc)
        if db is not None and record is not None:
            try:
                if failed_status is not None and hasattr(record, status_field):
                    setattr(record, status_field, failed_status)
                if hasattr(record, error_field):
                    setattr(record, error_field, f"queue unavailable: {exc}"[:500])
                elif hasattr(record, "processing_status"):
                    setattr(record, "processing_status", "FAILED")
                await db.commit()
            except Exception:
                await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Background task queue unavailable; job marked FAILED.",
        ) from exc

    if owner_id is not None or project_id is not None:
        try:
            await record_task_owner(task.id, owner_id=owner_id, project_id=project_id)
        except Exception:
            pass
    return task
