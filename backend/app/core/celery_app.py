import os
import sys
from pathlib import Path
from celery import Celery
from app.core.config import settings


def detect_celery_process_role() -> str:
    """Return 'worker' when running as Celery worker/beat, otherwise 'client'."""
    explicit = os.environ.get("CELERY_PROCESS_ROLE", "").strip().lower()
    if explicit in {"worker", "beat"}:
        return "worker"
    if explicit == "client":
        return "client"
    argv0 = Path(sys.argv[0]).name.lower() if sys.argv else ""
    args_lower = [a.lower() for a in sys.argv[1:6]]
    if "celery" in argv0 and any(tok in {"worker", "beat"} for tok in args_lower):
        return "worker"
    return "client"


def configure_celery_for_role(role: str) -> dict:
    """Build role-specific Celery settings: fast-fail client vs unlimited-retry worker."""
    is_worker = role.strip().lower() in {"worker", "beat"}
    base_cfg = {
        "task_serializer": "json",
        "accept_content": ["json"],
        "result_serializer": "json",
        "timezone": "UTC",
        "enable_utc": True,
        "result_expires": 3600,
        "task_acks_late": True,
        "task_reject_on_worker_lost": True,
        "task_time_limit": 900,
        "task_soft_time_limit": 840,
        "worker_max_tasks_per_child": 100,
        "imports": [
            "app.tasks.analyzer_tasks",
            "app.tasks.execution_tasks",
            "app.tasks.generation_tasks",
            "app.tasks.analysis_tasks",
            "app.tasks.cicd_tasks",
            "app.tasks.ml_tasks",
            "app.tasks.regression_tasks",
            "app.tasks.reaper",
        ],
        "beat_schedule": {
            "reap-stuck-jobs": {
                "task": "tasks.reap_stuck_jobs",
                "schedule": 30.0,
            }
        },
    }
    if is_worker:
        base_cfg.update(
            task_publish_retry=True,
            broker_connection_timeout=5.0,
            broker_connection_retry=True,
            broker_connection_retry_on_startup=True,
            broker_connection_max_retries=None,
            broker_transport_options={
                "visibility_timeout": 1800,
                "socket_timeout": 5.0,
                "socket_connect_timeout": 5.0,
                "retry_on_timeout": True,
            },
        )
    else:
        base_cfg.update(
            task_publish_retry=False,
            broker_connection_timeout=2.0,
            broker_connection_retry=False,
            broker_connection_retry_on_startup=False,
            broker_connection_max_retries=0,
            broker_transport_options={
                "visibility_timeout": 1800,
                "socket_timeout": 2.0,
                "socket_connect_timeout": 2.0,
                "retry_on_timeout": False,
            },
        )
    return base_cfg


celery_app = Celery(
    "astra_worker",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND
)

celery_app.conf.update(configure_celery_for_role(detect_celery_process_role()))


@celery_app.task(name="tasks.health_check_task")
def health_check_task(payload: dict = None) -> dict:
    """Sample infrastructure verification task."""
    return {
        "status": "SUCCESS",
        "message": "Celery worker operational",
        "payload": payload or {}
    }
