import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional
from fastapi import FastAPI, status, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
import redis.asyncio as aioredis

from app.core.config import settings
import app.db.session as _db_session
from app.api.v1 import auth, admin, projects, tasks, analyzer, execution, generator, intelligence, failure_analysis, ml, regression, webhooks, cicd, analytics, benchmarks, repair, code_editor

# Configure logging
logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("astra")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info(f"Starting {settings.PROJECT_NAME} v{settings.VERSION} [{settings.ENVIRONMENT}]")
    for warning_msg in settings.get_startup_security_warnings():
        logger.warning(warning_msg)
    try:
        from app.tasks.reaper import reap_stuck_jobs_async
        reaped = await reap_stuck_jobs_async()
        if reaped:
            logger.warning("Startup stuck-job reaper marked %d stale job(s) FAILED.", reaped)
    except Exception as exc:
        logger.debug("Startup stuck-job reaper skipped: %s", exc)
    yield
    logger.info(f"Shutting down {settings.PROJECT_NAME}")


def _build_error_response(request: Request, status_code: int, detail: str, request_id: str) -> JSONResponse:
    origin = request.headers.get("origin")
    headers = {}
    if origin and origin in settings.CORS_ORIGINS:
        headers["Access-Control-Allow-Origin"] = origin
        headers["Access-Control-Allow-Credentials"] = "true"
        headers["Vary"] = "Origin"
    return JSONResponse(
        status_code=status_code,
        content={"detail": detail, "request_id": request_id},
        headers=headers,
    )


async def database_unavailable_exception_handler(request: Request, exc: OperationalError):
    request_id = str(uuid.uuid4())
    logger.error(
        f"Database unavailable [{request_id}] on {request.method} {request.url.path}: {type(exc).__name__}",
        exc_info=True,
    )
    return _build_error_response(
        request,
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "Database service temporarily unavailable.",
        request_id,
    )


async def unhandled_exception_handler(request: Request, exc: Exception):
    request_id = str(uuid.uuid4())
    logger.error(
        f"Unhandled server error [{request_id}] on {request.method} {request.url.path}: {exc}",
        exc_info=True,
    )
    return _build_error_response(
        request,
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        "An internal server error occurred.",
        request_id,
    )


def create_app(environment: Optional[str] = None) -> FastAPI:
    effective_env = (environment or settings.ENVIRONMENT or "development").strip().lower()
    is_dev = effective_env == "development"

    application = FastAPI(
        title=settings.PROJECT_NAME,
        version=settings.VERSION,
        description="ASTRA — Intelligent Automated Software Testing & Defect Detection Platform API",
        openapi_url=f"{settings.API_V1_STR}/openapi.json" if is_dev else None,
        docs_url="/docs" if is_dev else None,
        redoc_url="/redoc" if is_dev else None,
        lifespan=lifespan,
    )

    # Configure CORS Middleware
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Configure Rate Limiting via slowapi
    from app.core.rate_limit import limiter, RateLimitExceeded, _rate_limit_exceeded_handler
    application.state.limiter = limiter
    application.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    application.add_exception_handler(OperationalError, database_unavailable_exception_handler)
    application.add_exception_handler(Exception, unhandled_exception_handler)

    @application.get("/health", status_code=status.HTTP_200_OK, tags=["Health"])
    @application.get(f"{settings.API_V1_STR}/health", status_code=status.HTTP_200_OK, tags=["Health"])
    async def health_check():
        """Basic process liveness probe."""
        return {
            "status": "healthy",
            "service": settings.PROJECT_NAME,
            "version": settings.VERSION,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    @application.get("/health/ready", status_code=status.HTTP_200_OK, tags=["Health"])
    @application.get(f"{settings.API_V1_STR}/health/ready", status_code=status.HTTP_200_OK, tags=["Health"])
    async def readiness_check():
        """Readiness probe checking PostgreSQL database and Redis connectivity."""
        db_status = False
        redis_status = False

        try:
            async with _db_session.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
                db_status = True
        except Exception as exc:
            logger.error(f"Readiness check failed for PostgreSQL: {exc}")

        try:
            r = aioredis.from_url(settings.REDIS_URL, socket_timeout=1.0, socket_connect_timeout=1.0)
            await r.ping()
            await r.aclose()
            redis_status = True
        except Exception as exc:
            logger.error(f"Readiness check failed for Redis: {exc}")

        is_ready = db_status and redis_status
        return JSONResponse(
            status_code=status.HTTP_200_OK if is_ready else status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "ready" if is_ready else "not_ready",
                "dependencies": {
                    "database": "online" if db_status else "offline",
                    "redis": "online" if redis_status else "offline",
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )

    # Register V1 API Routers
    application.include_router(auth.router, prefix=settings.API_V1_STR)
    application.include_router(admin.router, prefix=settings.API_V1_STR)
    application.include_router(projects.router, prefix=settings.API_V1_STR)
    application.include_router(tasks.router, prefix=settings.API_V1_STR)
    application.include_router(analyzer.router, prefix=settings.API_V1_STR)
    application.include_router(execution.router, prefix=settings.API_V1_STR)
    application.include_router(generator.router, prefix=settings.API_V1_STR)
    application.include_router(intelligence.router, prefix=settings.API_V1_STR)
    application.include_router(failure_analysis.router, prefix=settings.API_V1_STR)
    application.include_router(ml.router, prefix=settings.API_V1_STR)
    application.include_router(regression.router, prefix=settings.API_V1_STR)
    application.include_router(webhooks.router, prefix=settings.API_V1_STR)
    application.include_router(cicd.router, prefix=settings.API_V1_STR)
    application.include_router(analytics.router, prefix=f"{settings.API_V1_STR}/analytics")
    application.include_router(benchmarks.router, prefix=f"{settings.API_V1_STR}/benchmarks")
    application.include_router(repair.router, prefix=settings.API_V1_STR)
    application.include_router(code_editor.router, prefix=settings.API_V1_STR)
    return application


app = create_app()



