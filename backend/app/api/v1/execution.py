import uuid
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, status, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy import select
from app.db.session import get_db
from app.core.rate_limit import limiter
from app.schemas.execution import (
    TestSuiteGenerateRequest,
    TestSuiteResponse,
    TestSuiteListResponse,
    TestRunCreateRequest,
    TestRunResponse,
    TestRunListResponse,
    TestResultResponse,
    TestResultListResponse,
    TestCaseResponse,
    TestCaseListResponse,
    SandboxStartRequest,
)
from app.services import execution_service
from app.services.sandbox_server_service import SandboxServerService
from app.core.permissions import require_owned_resource, require_project_access
from app.core.security import get_current_user
from app.models.domain import Project, TestRun, TestSuite, User, UserRole

router = APIRouter(prefix="", tags=["Test Execution Engine"])


@router.post("/projects/{project_id}/test-suites/generate", response_model=TestSuiteResponse, status_code=status.HTTP_201_CREATED)
async def generate_synthetic_test_suite(
    project_id: uuid.UUID,
    payload: Optional[TestSuiteGenerateRequest] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    _proj: Project = require_project_access(allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER, UserRole.TESTER]),
):
    """Generate a synthetic test suite from AST static analysis endpoints."""
    custom_name = payload.name if payload else None
    suite = await execution_service.generate_synthetic_suite(db, project_id, custom_name, current_user)
    return suite


@router.get("/projects/{project_id}/test-suites", response_model=TestSuiteListResponse)
async def list_project_test_suites(
    project_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """List all generated test suites for a project."""
    items, total = await execution_service.get_project_test_suites(db, project_id, current_user, page=page, page_size=page_size)
    return TestSuiteListResponse(
        items=[TestSuiteResponse.model_validate(s) for s in items],
        total=total,
        page=page,
        page_size=page_size
    )


@router.post("/projects/{project_id}/test-runs", response_model=TestRunResponse, status_code=status.HTTP_202_ACCEPTED)
@limiter.limit("10/hour")
async def dispatch_test_run(
    request: Request,
    project_id: uuid.UUID,
    payload: TestRunCreateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    _proj: Project = require_project_access(allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER, UserRole.TESTER]),
):
    """Dispatch an asynchronous test suite execution run."""
    test_run = await execution_service.trigger_test_run(
        db=db,
        project_id=project_id,
        suite_id=payload.suite_id,
        target_base_url=payload.target_base_url,
        use_sandbox_server=payload.use_sandbox_server,
        health_check_path=payload.health_check_path or "/health",
        current_user=current_user
    )
    return test_run


@router.get("/projects/{project_id}/test-runs", response_model=TestRunListResponse)
async def list_project_test_runs(
    project_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """List test run execution history for a project."""
    items, total = await execution_service.get_project_test_runs(db, project_id, current_user, page=page, page_size=page_size)
    return TestRunListResponse(
        items=[TestRunResponse.model_validate(r) for r in items],
        total=total,
        page=page,
        page_size=page_size
    )


@router.get("/test-runs/{test_run_id}", response_model=TestRunResponse)
async def get_test_run_status(
    test_run_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Retrieve details and real-time status of a specific test run."""
    run = await execution_service.get_test_run_by_id(db, test_run_id, current_user)
    return run


@router.get("/test-runs/{test_run_id}/results", response_model=TestResultListResponse)
async def get_test_run_step_results(
    test_run_id: uuid.UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Retrieve detailed step-by-step test result items for a test run."""
    items, total = await execution_service.get_test_run_results(db, test_run_id, current_user, page=page, page_size=page_size)
    return TestResultListResponse(
        items=[TestResultResponse.model_validate(r) for r in items],
        total=total,
        page=page,
        page_size=page_size
    )


@router.post("/test-runs/{test_run_id}/cancel", response_model=TestRunResponse)
async def cancel_active_test_run(
    test_run_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    _run: TestRun = require_owned_resource(
        TestRun, "test_run_id", allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER, UserRole.TESTER]
    ),
):
    """Trigger cooperative cancellation for a running test execution."""
    run = await execution_service.cancel_test_run(db, test_run_id, current_user)
    return run


@router.get("/test-suites/{suite_id}/cases", response_model=TestCaseListResponse)
async def list_suite_test_cases(
    suite_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    _suite: TestSuite = require_owned_resource(TestSuite, "suite_id"),
):
    """Retrieve all test case specifications and assertions for a test suite."""
    from app.models.domain import TestCase
    stmt = (
        select(TestCase)
        .where(TestCase.suite_id == suite_id)
        .order_by(TestCase.execution_order.asc())
    )
    res = await db.execute(stmt)
    cases = res.scalars().all()
    return TestCaseListResponse(
        items=[TestCaseResponse.model_validate(c) for c in cases],
        total=len(cases)
    )


@router.get("/projects/{project_id}/sandbox/available-port")
async def get_sandbox_available_port(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    from engine.execution.sandbox_client import SandboxRequestError, SandboxUnavailableError

    proj = await get_project_or_403(project_id=project_id, current_user=current_user, db=db)
    try:
        port = SandboxServerService.get_suggested_port()
    except SandboxRequestError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except SandboxUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    return {
        "project_id": project_id,
        "suggested_port": port,
        "project_name": proj.name,
        "suggested_mode": "HYBRID",
        "health_check_path": "/health"
    }


from app.core.permissions import get_project_or_403


@router.post("/projects/{project_id}/sandbox/start")
@limiter.limit("10/hour")
async def start_sandbox_server(
    request: Request,
    project_id: uuid.UUID,
    payload: SandboxStartRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    _proj: Project = require_project_access(allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER, UserRole.TESTER]),
):
    """Launch the application sandbox server on an allocated free port."""
    from engine.execution.sandbox_client import SandboxRequestError, SandboxUnavailableError
    try:
        status_info = await SandboxServerService.start_server(
            db=db,
            project_id=project_id,
            port=payload.port,
            mode=payload.mode.value if hasattr(payload.mode, "value") else str(payload.mode)
        )
        return status_info
    except SandboxRequestError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except SandboxUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.get("/projects/{project_id}/sandbox/status")
async def get_sandbox_server_status(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Check the real-time operational status of the project's sandbox server."""
    from engine.execution.sandbox_client import SandboxRequestError, SandboxUnavailableError

    await get_project_or_403(project_id=project_id, current_user=current_user, db=db)
    try:
        return SandboxServerService.get_server_status(str(project_id))
    except SandboxRequestError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except SandboxUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc


@router.post("/projects/{project_id}/sandbox/stop")
async def stop_sandbox_server(
    project_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    _proj: Project = require_project_access(allowed_roles=[UserRole.ADMIN, UserRole.DEVELOPER, UserRole.TESTER]),
):
    """Terminate and turn off the active sandbox server."""
    from engine.execution.sandbox_client import SandboxRequestError, SandboxUnavailableError

    try:
        return await SandboxServerService.stop_server(str(project_id))
    except SandboxRequestError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except SandboxUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc

