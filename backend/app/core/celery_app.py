from celery import Celery
from app.core.config import settings

celery_app = Celery(
    "astra_worker",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    result_expires=3600,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    task_time_limit=900,
    task_soft_time_limit=840,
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
    worker_max_tasks_per_child=100,
    imports=[
        "app.tasks.analyzer_tasks",
        "app.tasks.execution_tasks",
        "app.tasks.generation_tasks",
        "app.tasks.analysis_tasks",
        "app.tasks.cicd_tasks",
        "app.tasks.ml_tasks",
        "app.tasks.regression_tasks",
        "app.tasks.reaper",
    ],
    beat_schedule={
        "reap-stuck-jobs": {
            "task": "tasks.reap_stuck_jobs",
            "schedule": 120.0,
        }
    },
)


@celery_app.task(name="tasks.health_check_task")
def health_check_task(payload: dict = None) -> dict:
    """Sample infrastructure verification task."""
    return {
        "status": "SUCCESS",
        "message": "Celery worker operational",
        "payload": payload or {}
    }
