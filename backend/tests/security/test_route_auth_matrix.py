"""WS2 permanent regression guards: route-auth allowlist, permission matrix, auto-generated cross-tenant IDOR matrix, and VIEWER mutation blocks."""

import uuid
from unittest.mock import patch
import pytest
from fastapi.routing import APIRoute, APIWebSocketRoute
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import permissions as permissions_mod
from app.core.permissions import get_project_or_403
from app.core.rate_limit import limiter
from app.core.security import create_access_token, get_password_hash
from app.main import app
from app.models.canonical import G2Defect, G2RepairCandidate, G2RepairJob
from app.models.domain import (
    BenchmarkRunModel,
    BenchmarkRunStatus,
    FailureAnalysisModel,
    GenerationJob,
    GenerationJobStatus,
    HealingCandidateModel,
    HealingCandidateStatus,
    LanguageFramework,
    NotificationChannelModel,
    Project,
    ProjectAnalysis,
    ProjectMember,
    QualityReportModel,
    RegressionAnalysisModel,
    RequirementDocument,
    RequirementSpecModel,
    User,
    UserRole,
)


PUBLIC_ROUTE_ALLOWLIST = {
    ("GET", "/health"),
    ("GET", "/api/v1/health"),
    ("GET", "/health/ready"),
    ("GET", "/api/v1/health/ready"),
    ("POST", "/api/v1/auth/register"),
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/refresh"),
    ("POST", "/api/v1/webhooks/github"),
    ("POST", "/api/v1/webhooks/github/{project_id}"),
    ("POST", "/api/v1/repair/webhooks/github/pr-merged"),
    ("POST", "/api/v1/repair/webhooks/github/{project_id}/pr-merged"),
    ("GET", "/docs"),
    ("GET", "/docs/oauth2-redirect"),
    ("GET", "/redoc"),
    ("GET", "/api/v1/openapi.json"),
}


def _collect_dep_names(dependant, out: list[str]) -> None:
    for dep in getattr(dependant, "dependencies", []):
        call = getattr(dep, "call", None)
        name = getattr(call, "__qualname__", getattr(call, "__name__", repr(call)))
        out.append(str(name))
        _collect_dep_names(dep, out)


def _iter_routes(application):
    """Yield flat route / route-context entries across Starlette/FastAPI versions."""
    for route in application.routes:
        if hasattr(route, "effective_route_contexts"):
            for ctx in route.effective_route_contexts():
                yield ctx
        else:
            yield route


def test_all_routes_require_auth_unless_allowlisted():
    """Every non-allowlisted HTTP/WebSocket route in app.routes must carry an authentication dependency."""
    missing_auth = []
    checked = 0
    for route in _iter_routes(app):
        orig = getattr(route, "original_route", route)
        if isinstance(orig, APIRoute):
            checked += 1
            dep_names: list[str] = []
            _collect_dep_names(route.dependant, dep_names)
            has_auth = any("get_current_user" in d or "OAuth2PasswordBearer" in d for d in dep_names)
            for method in route.methods or []:
                if method in {"HEAD", "OPTIONS"}:
                    continue
                if (method, route.path) in PUBLIC_ROUTE_ALLOWLIST:
                    continue
                if not has_auth:
                    missing_auth.append((method, route.path))
        elif isinstance(orig, APIWebSocketRoute):
            checked += 1
            dep_names = []
            _collect_dep_names(route.dependant, dep_names)
            if not any("get_current_user" in d for d in dep_names):
                missing_auth.append(("WS", route.path))

    assert checked >= 80, f"Expected >= 80 API routes, only inspected {checked}"
    assert not missing_auth, f"Routes missing authentication dependency: {missing_auth}"


@pytest.mark.asyncio
async def test_get_project_or_403_effective_role_matrix(db_session: AsyncSession):
    """Test {global ADMIN, DEVELOPER, VIEWER} x {owner, member VIEWER/TESTER/DEVELOPER/ADMIN, non-member} plus Redis-down ADMIN 503."""
    from fastapi import HTTPException

    owner = User(
        email=f"perm_owner_{uuid.uuid4().hex[:6]}@astra.local",
        hashed_password=get_password_hash("Pass123!"),
        full_name="Owner",
        role=UserRole.DEVELOPER,
        is_active=True,
        is_approved=True,
    )
    g_admin = User(
        email=f"perm_gadmin_{uuid.uuid4().hex[:6]}@astra.local",
        hashed_password=get_password_hash("Pass123!"),
        full_name="Global Admin",
        role=UserRole.ADMIN,
        is_active=True,
        is_approved=True,
    )
    g_dev = User(
        email=f"perm_gdev_{uuid.uuid4().hex[:6]}@astra.local",
        hashed_password=get_password_hash("Pass123!"),
        full_name="Global Dev",
        role=UserRole.DEVELOPER,
        is_active=True,
        is_approved=True,
    )
    g_viewer = User(
        email=f"perm_gview_{uuid.uuid4().hex[:6]}@astra.local",
        hashed_password=get_password_hash("Pass123!"),
        full_name="Global Viewer",
        role=UserRole.VIEWER,
        is_active=True,
        is_approved=True,
    )
    non_member = User(
        email=f"perm_nonmem_{uuid.uuid4().hex[:6]}@astra.local",
        hashed_password=get_password_hash("Pass123!"),
        full_name="Non Member",
        role=UserRole.DEVELOPER,
        is_active=True,
        is_approved=True,
    )
    db_session.add_all([owner, g_admin, g_dev, g_viewer, non_member])
    await db_session.flush()

    # Project 1: global DEVELOPER is explicitly downgraded to ProjectMember(VIEWER);
    # global VIEWER is explicitly elevated on this project to ProjectMember(DEVELOPER).
    proj = Project(
        name="Matrix Proj 1",
        repository_url="https://github.com/org/matrix1",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=owner.id,
    )
    db_session.add(proj)
    await db_session.flush()

    db_session.add_all([
        ProjectMember(project_id=proj.id, user_id=g_dev.id, role=UserRole.VIEWER),
        ProjectMember(project_id=proj.id, user_id=g_viewer.id, role=UserRole.DEVELOPER),
    ])
    await db_session.commit()

    # 1. Owner passes reads and DEVELOPER mutations
    assert (await get_project_or_403(proj.id, owner, db_session, min_role=UserRole.DEVELOPER)).id == proj.id

    # 2. Global ADMIN passes even without membership
    assert (await get_project_or_403(proj.id, g_admin, db_session, min_role=UserRole.ADMIN)).id == proj.id

    # 3. Global ADMIN still fails closed with 503 when min_role=ADMIN and Redis is down
    with patch("app.core.security.get_redis_client", return_value=None):
        with pytest.raises(HTTPException) as exc503:
            await get_project_or_403(proj.id, g_admin, db_session, min_role=UserRole.ADMIN)
        assert exc503.value.status_code == 503

    # 4. Global DEVELOPER who is ProjectMember(VIEWER) can read, but MUST be blocked from mutations (F-14)
    assert (await get_project_or_403(proj.id, g_dev, db_session)).id == proj.id
    for kwargs in [
        {"min_role": UserRole.TESTER},
        {"min_role": UserRole.DEVELOPER},
        {"allowed_roles": [UserRole.ADMIN, UserRole.DEVELOPER]},
    ]:
        with pytest.raises(HTTPException) as exc:
            await get_project_or_403(proj.id, g_dev, db_session, **kwargs)
        assert exc.value.status_code == 403

    # 5. Global VIEWER who is ProjectMember(DEVELOPER) evaluates against effective_role=DEVELOPER
    assert (await get_project_or_403(proj.id, g_viewer, db_session, min_role=UserRole.DEVELOPER)).id == proj.id
    assert (await get_project_or_403(proj.id, g_viewer, db_session, allowed_roles=[UserRole.DEVELOPER])).id == proj.id
    with pytest.raises(HTTPException) as exc_admin:
        await get_project_or_403(proj.id, g_viewer, db_session, min_role=UserRole.ADMIN)
    assert exc_admin.value.status_code == 403

    # 6. Non-member is rejected with 403
    with pytest.raises(HTTPException) as exc_non:
        await get_project_or_403(proj.id, non_member, db_session)
    assert exc_non.value.status_code == 403


async def _seed_two_tenants(db_session: AsyncSession):
    """Create Tenant A (fully populated via direct DB inserts) and Tenant B (clean outsider)."""
    from app.models.domain import TestCase, TestOutcome, TestResult, TestRun, TestSuite, TestType

    user_a = User(
        email=f"tenA_{uuid.uuid4().hex[:6]}@astra.local",
        hashed_password=get_password_hash("PassA123!"),
        full_name="Tenant A Dev",
        role=UserRole.DEVELOPER,
        is_active=True,
        is_approved=True,
    )
    user_b = User(
        email=f"tenB_{uuid.uuid4().hex[:6]}@astra.local",
        hashed_password=get_password_hash("PassB123!"),
        full_name="Tenant B Dev",
        role=UserRole.DEVELOPER,
        is_active=True,
        is_approved=True,
    )
    user_a_viewer = User(
        email=f"tenA_viewer_{uuid.uuid4().hex[:6]}@astra.local",
        hashed_password=get_password_hash("PassV123!"),
        full_name="Tenant A Project Viewer",
        # Global DEVELOPER assigned as project VIEWER on Project A (catches F-14 global-role bypasses!)
        role=UserRole.DEVELOPER,
        is_active=True,
        is_approved=True,
    )
    admin = User(
        email=f"tenAdmin_{uuid.uuid4().hex[:6]}@astra.local",
        hashed_password=get_password_hash("Admin123!"),
        full_name="Global Admin",
        role=UserRole.ADMIN,
        is_active=True,
        is_approved=True,
    )
    db_session.add_all([user_a, user_b, user_a_viewer, admin])
    await db_session.flush()

    proj_a = Project(
        name=f"Tenant A Project {uuid.uuid4().hex[:6]}",
        repository_url="https://github.com/org/tenant-a",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=user_a.id,
    )
    proj_b = Project(
        name=f"Tenant B Project {uuid.uuid4().hex[:6]}",
        repository_url="https://github.com/org/tenant-b",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=user_b.id,
    )
    db_session.add_all([proj_a, proj_b])
    await db_session.flush()

    db_session.add(ProjectMember(project_id=proj_a.id, user_id=user_a_viewer.id, role=UserRole.VIEWER))

    analysis_a = ProjectAnalysis(
        project_id=proj_a.id,
        repository_url=proj_a.repository_url,
        branch="main",
        status="COMPLETED",
    )
    suite_a = TestSuite(project_id=proj_a.id, name="Suite A", total_cases=1)
    req_doc_a = RequirementDocument(
        project_id=proj_a.id, filename="prd.md", source_type="MARKDOWN", content="# Req A"
    )
    db_session.add_all([analysis_a, suite_a, req_doc_a])
    await db_session.flush()

    req_spec_a = RequirementSpecModel(
        project_id=proj_a.id,
        document_id=req_doc_a.id,
        req_code="REQ-A1",
        title="Req A1",
        description="Desc A",
        req_type="FUNCTIONAL",
        status="DRAFT",
        mapping_status="UNMAPPED",
    )
    tc_a = TestCase(
        suite_id=suite_a.id,
        name="TC A",
        test_type=TestType.HAPPY_PATH,
        specification={"method": "GET", "path": "/secret-a"},
        execution_order=1,
    )
    run_a = TestRun(project_id=proj_a.id, suite_id=suite_a.id, total_tests=5, passed_tests=4, failed_tests=1, triggered_by=user_a.id)
    gen_job_a = GenerationJob(
        project_id=proj_a.id,
        analysis_id=analysis_a.id,
        status=GenerationJobStatus.PENDING,
        configuration={},
        configuration_hash="cfgA",
        seed=1,
    )
    reg_a = RegressionAnalysisModel(
        project_id=proj_a.id,
        analysis_fingerprint=f"fp_{uuid.uuid4().hex[:10]}",
        base_commit="aaa111",
        target_commit="bbb222",
    )
    notif_a = NotificationChannelModel(
        project_id=proj_a.id,
        channel_type="SLACK",
        name="Tenant A Alerts",
        encrypted_target_url="enc_v1:dummy",
    )
    report_a = QualityReportModel(
        project_id=proj_a.id,
        title="Confidential Report A",
        quality_score=98.0,
        summary_metrics={},
        html_content="<h1>Secret A</h1>",
        sha256_hash="a" * 64,
    )
    bench_a = BenchmarkRunModel(
        mode="MODE_D_HYBRID",
        status=BenchmarkRunStatus.COMPLETED,
    )
    db_session.add_all([req_spec_a, tc_a, run_a, gen_job_a, reg_a, notif_a, report_a, bench_a])
    await db_session.flush()

    res_a = TestResult(
        test_run_id=run_a.id,
        test_case_id=tc_a.id,
        endpoint="/secret-a",
        method="GET",
        outcome=TestOutcome.FAIL,
        status_code=500,
    )
    db_session.add(res_a)
    await db_session.flush()

    fa_a = FailureAnalysisModel(
        project_id=proj_a.id,
        run_id=run_a.id,
        test_result_id=str(res_a.id),
        test_case_id=str(tc_a.id),
        category="APPLICATION_BUG",
        summary="Bug A",
        error_message="ZeroDivisionError",
        failing_file="a.py",
        failing_line=10,
        failing_function="fn_a",
        fingerprint=f"fpA_{uuid.uuid4().hex[:6]}",
        status="OPEN",
    )
    db_session.add(fa_a)
    await db_session.flush()

    defect_a = G2Defect(
        id=fa_a.id,
        project_id=proj_a.id,
        defect_key=f"DEF-{uuid.uuid4().hex[:4].upper()}",
        title="Defect A",
        description="Location: app/service.py",
        severity="MAJOR",
        priority="P2",
        status="NEW",
        fingerprint=fa_a.fingerprint,
        source="AUTOMATED_ANALYSIS",
    )
    heal_a = HealingCandidateModel(
        project_id=proj_a.id,
        test_case_id=tc_a.id,
        failure_analysis_id=fa_a.id,
        source_run_id=run_a.id,
        original_specification={"expected_status": 200},
        proposed_specification={"expected_status": 201},
        patch_operations=[],
        confidence=0.95,
        status=HealingCandidateStatus.PENDING,
    )
    rjob_a = G2RepairJob(
        defect_id=defect_a.id,
        project_id=proj_a.id,
        status="COMPLETED",
        trigger_type="MANUAL",
        engine_version="2.0",
        source_commit_sha="a" * 40,
        config_hash="cfg",
        request_hash="req",
    )
    db_session.add_all([defect_a, heal_a, rjob_a])
    await db_session.flush()

    rcand_a = G2RepairCandidate(
        repair_job_id=rjob_a.id,
        defect_id=defect_a.id,
        candidate_rank=1,
        generation_method="MUTATOR",
        mutator_type="GUARD",
        target_file="a.py",
        patch_diff="--- a\n+++ b\n",
        candidate_hash=uuid.uuid4().hex,
        patch_scope="SCOPE_1",
        ranking_score=0.9,
        status="VERIFIED",
        base_commit_sha="a" * 40,
        target_ast_hash="b" * 64,
        target_node_type="FunctionDef",
        patch_sha256="c" * 64,
    )
    db_session.add(rcand_a)
    await db_session.flush()

    # Record ownership for Redis/memory-scoped Celery tasks
    record_task_owner = getattr(permissions_mod, "record_task_owner", None)

    task_a_id = f"task-a-{uuid.uuid4().hex}"
    if record_task_owner is not None:
        await record_task_owner(task_a_id, owner_id=user_a.id, project_id=proj_a.id)

    await db_session.commit()

    return {
        "user_a": user_a,
        "user_b": user_b,
        "user_a_viewer": user_a_viewer,
        "admin": admin,
        "proj_a": proj_a,
        "proj_b": proj_b,
        "suite_a": suite_a,
        "tc_a": tc_a,
        "run_a": run_a,
        "gen_job_a": gen_job_a,
        "req_spec_a": req_spec_a,
        "fa_a": fa_a,
        "defect_a": defect_a,
        "heal_a": heal_a,
        "rjob_a": rjob_a,
        "rcand_a": rcand_a,
        "reg_a": reg_a,
        "notif_a": notif_a,
        "report_a": report_a,
        "bench_a": bench_a,
        "task_a_id": task_a_id,
    }


@pytest.mark.asyncio
async def test_cross_tenant_matrix_blocks_every_path_param_route(
    client: AsyncClient, db_session: AsyncSession
):
    """Auto-generated matrix from app.routes: User B calling ANY route with Tenant A IDs gets 401/403/404 (never 2xx/422/5xx)."""
    data = await _seed_two_tenants(db_session)
    tok_b = create_access_token(subject=data["user_b"].id, token_version=data["user_b"].token_version)
    headers_b = {"Authorization": f"Bearer {tok_b}"}

    param_values = {
        "project_id": str(data["proj_a"].id),
        "user_id": str(data["user_a"].id),
        "task_id": str(data["task_a_id"]),
        "test_run_id": str(data["run_a"].id),
        "run_id": str(data["run_a"].id),
        "suite_id": str(data["suite_a"].id),
        "job_id": str(data["gen_job_a"].id) if False else None,  # filled per route prefix below
        "requirement_id": str(data["req_spec_a"].id),
        "defect_id": str(data["defect_a"].id),
        "test_case_id": str(data["tc_a"].id),
        "candidate_id": None,  # filled per route prefix below
        "analysis_id": str(data["reg_a"].id),
        "channel_id": str(data["notif_a"].id),
        "report_id": str(data["report_a"].id),
        "bug_id": str(uuid.uuid4()),
    }

    prev_enabled = limiter.enabled
    limiter.enabled = False
    breaches = []
    non_404_child_routes = []
    tested = 0

    try:
        for route in _iter_routes(app):
            orig = getattr(route, "original_route", route)
            if not isinstance(orig, APIRoute) or not route.param_convertors:
                continue
            for method in sorted(route.methods or []):
                if method in {"HEAD", "OPTIONS"}:
                    continue

                # Resolve context-specific IDs for ambiguous param names
                resolved = route.path
                for pname in route.param_convertors:
                    if pname == "job_id":
                        val = str(data["rjob_a"].id) if "/repair/" in route.path else str(data["gen_job_a"].id)
                    elif pname == "candidate_id":
                        val = str(data["rcand_a"].id) if "/repair/" in route.path else str(data["heal_a"].id)
                    elif pname == "run_id":
                        val = str(data["bench_a"].id) if "/benchmarks/" in route.path else str(data["run_a"].id)
                    else:
                        val = param_values[pname]
                    resolved = resolved.replace(f"{{{pname}}}", val)

                resp = await client.request(method, resolved, headers=headers_b)
                tested += 1
                # Benchmark evaluation runs are non-tenant platform data readable by any authenticated user.
                if route.path.startswith("/api/v1/benchmarks/"):
                    if resp.status_code not in (200, 404):
                        breaches.append((method, route.path, resolved, resp.status_code, resp.text[:140]))
                    continue

                if resp.status_code not in (401, 403, 404):
                    breaches.append((method, route.path, resolved, resp.status_code, resp.text[:140]))

                # Single-child routes (no {project_id}, non-/admin/) must return 404 on cross-tenant access
                if (
                    "project_id" not in route.param_convertors
                    and "/admin/" not in route.path
                    and resp.status_code != 404
                ):
                    non_404_child_routes.append((method, route.path, resp.status_code))

                # Also verify nested {proj_b.id} + User A's child_id cannot cross tenants
                if "project_id" in route.param_convertors and len(route.param_convertors) > 1:
                    nested_b = resolved.replace(str(data["proj_a"].id), str(data["proj_b"].id))
                    resp_nested = await client.request(method, nested_b, headers=headers_b)
                    tested += 1
                    if resp_nested.status_code not in (401, 403, 404):
                        breaches.append((method, f"{route.path} (own proj_b + child_a)", nested_b, resp_nested.status_code, resp_nested.text[:140]))
    finally:
        limiter.enabled = prev_enabled

    assert tested >= 40
    assert not breaches, f"Cross-tenant authorization breaches: {breaches}"
    assert not non_404_child_routes, f"Child-ID routes leaked existence instead of 404: {non_404_child_routes}"


@pytest.mark.asyncio
async def test_project_viewer_blocked_from_all_mutating_routes(
    client: AsyncClient, db_session: AsyncSession
):
    """A global DEVELOPER assigned as project VIEWER must get 403 on EVERY project/child mutating route (never 2xx/422/5xx)."""
    data = await _seed_two_tenants(db_session)
    v_user = data["user_a_viewer"]
    tok_v = create_access_token(subject=v_user.id, token_version=v_user.token_version)
    headers_v = {"Authorization": f"Bearer {tok_v}"}

    # Also test a true global VIEWER on non-project mutating routes (/projects/, /tasks/test, /benchmarks/run(s))
    global_viewer = User(
        email=f"gview_mut_{uuid.uuid4().hex[:6]}@astra.local",
        hashed_password=get_password_hash("PassGV123!"),
        full_name="Global Viewer",
        role=UserRole.VIEWER,
        is_active=True,
        is_approved=True,
    )
    db_session.add(global_viewer)
    await db_session.commit()
    tok_gv = create_access_token(subject=global_viewer.id, token_version=global_viewer.token_version)
    headers_gv = {"Authorization": f"Bearer {tok_gv}"}

    skip_prefixes = ("/api/v1/auth/", "/api/v1/webhooks/", "/api/v1/repair/webhooks/")
    prev_enabled = limiter.enabled
    limiter.enabled = False
    failures = []
    mutating_checked = 0

    try:
        for route in _iter_routes(app):
            orig = getattr(route, "original_route", route)
            if not isinstance(orig, APIRoute):
                continue
            for method in sorted(route.methods or []):
                if method not in {"POST", "PUT", "PATCH", "DELETE"}:
                    continue
                if any(route.path.startswith(p) for p in skip_prefixes):
                    continue

                resolved = route.path
                for pname in route.param_convertors:
                    if pname == "project_id":
                        val = str(data["proj_a"].id)
                    elif pname == "user_id":
                        val = str(data["user_a"].id)
                    elif pname == "job_id":
                        val = str(data["rjob_a"].id) if "/repair/" in route.path else str(data["gen_job_a"].id)
                    elif pname == "candidate_id":
                        val = str(data["rcand_a"].id) if "/repair/" in route.path else str(data["heal_a"].id)
                    elif pname == "test_run_id" or pname == "run_id":
                        val = str(data["run_a"].id)
                    elif pname == "requirement_id":
                        val = str(data["req_spec_a"].id)
                    elif pname == "defect_id":
                        val = str(data["defect_a"].id)
                    elif pname == "test_case_id":
                        val = str(data["tc_a"].id)
                    elif pname == "channel_id":
                        val = str(data["notif_a"].id)
                    else:
                        val = str(uuid.uuid4())
                    resolved = resolved.replace(f"{{{pname}}}", val)

                # Project/child routes tested with project VIEWER (whose global role is DEVELOPER!)
                if route.param_convertors and not route.path.startswith("/api/v1/admin/"):
                    mutating_checked += 1
                    resp = await client.request(method, resolved, headers=headers_v)
                    if resp.status_code != 403:
                        failures.append(("project_viewer", method, route.path, resp.status_code, resp.text[:120]))

                # Global VIEWER tested on global/admin mutating routes
                if not route.param_convertors or route.path.startswith("/api/v1/admin/"):
                    mutating_checked += 1
                    resp_g = await client.request(method, resolved, headers=headers_gv)
                    if resp_g.status_code != 403:
                        failures.append(("global_viewer", method, route.path, resp_g.status_code, resp_g.text[:120]))
    finally:
        limiter.enabled = prev_enabled

    assert mutating_checked >= 25
    assert not failures, f"VIEWER allowed or returned non-403 on mutating routes: {failures}"


@pytest.mark.asyncio
async def test_task_status_and_analytics_overview_scoped_by_tenant(
    client: AsyncClient, db_session: AsyncSession
):
    """F-15: GET /tasks/{task_id} and GET /analytics/overview must isolate tenant data."""
    data = await _seed_two_tenants(db_session)
    tok_a = create_access_token(subject=data["user_a"].id, token_version=data["user_a"].token_version)
    tok_b = create_access_token(subject=data["user_b"].id, token_version=data["user_b"].token_version)
    tok_admin = create_access_token(subject=data["admin"].id, token_version=data["admin"].token_version)

    # 1. Task status isolation
    r_task_a = await client.get(f"/api/v1/tasks/{data['task_a_id']}", headers={"Authorization": f"Bearer {tok_a}"})
    assert r_task_a.status_code == 200
    r_task_b = await client.get(f"/api/v1/tasks/{data['task_a_id']}", headers={"Authorization": f"Bearer {tok_b}"})
    assert r_task_b.status_code == 404
    r_task_admin = await client.get(f"/api/v1/tasks/{data['task_a_id']}", headers={"Authorization": f"Bearer {tok_admin}"})
    assert r_task_admin.status_code == 200

    # 2. Analytics overview scoped to caller's accessible projects
    r_ov_b = await client.get("/api/v1/analytics/overview", headers={"Authorization": f"Bearer {tok_b}"})
    assert r_ov_b.status_code == 200
    ov_b = r_ov_b.json()
    assert ov_b["total_projects"] == 1
    assert ov_b["total_test_runs"] == 0

    r_ov_a = await client.get("/api/v1/analytics/overview", headers={"Authorization": f"Bearer {tok_a}"})
    assert r_ov_a.status_code == 200
    ov_a = r_ov_a.json()
    assert ov_a["total_projects"] == 1
    assert ov_a["total_test_runs"] == 1
    assert ov_a["total_tests_executed"] == 5

    r_ov_admin = await client.get("/api/v1/analytics/overview", headers={"Authorization": f"Bearer {tok_admin}"})
    assert r_ov_admin.status_code == 200
    assert r_ov_admin.json()["total_projects"] >= 2


def test_meta_unauthenticated_dummy_route_causes_matrix_failure():
    """Meta-test: registering an unauthenticated route on app causes test_all_routes_require_auth_unless_allowlisted to fail."""
    async def _unauth_dummy():
        return {"ok": True}

    dummy_route = APIRoute(
        path="/api/v1/__audit_unauth_dummy",
        endpoint=_unauth_dummy,
        methods=["GET"],
    )
    app.router.routes.append(dummy_route)
    try:
        with pytest.raises(AssertionError) as exc_info:
            test_all_routes_require_auth_unless_allowlisted()
        assert "/api/v1/__audit_unauth_dummy" in str(exc_info.value)
    finally:
        app.router.routes.remove(dummy_route)


@pytest.mark.asyncio
async def test_benchmarks_platform_data_access_policy(
    client: AsyncClient, db_session: AsyncSession
):
    """WS2b item 1: Benchmark reads are open to any authenticated user; POST /benchmarks/run(s) stay role-gated."""
    data = await _seed_two_tenants(db_session)
    gv = User(
        email=f"bench_gv_{uuid.uuid4().hex[:6]}@astra.local",
        hashed_password=get_password_hash("Pass123!"),
        full_name="Bench Viewer",
        role=UserRole.VIEWER,
        is_active=True,
        is_approved=True,
    )
    db_session.add(gv)
    await db_session.commit()

    tok_b = create_access_token(subject=data["user_b"].id, token_version=data["user_b"].token_version)
    tok_gv = create_access_token(subject=gv.id, token_version=gv.token_version)

    # Unauthenticated rejected with 401
    assert (await client.get(f"/api/v1/benchmarks/runs/{data['bench_a'].id}")).status_code == 401
    assert (await client.post("/api/v1/benchmarks/runs", json={"mode": "MODE_D_HYBRID"})).status_code == 401

    # Any authenticated user (including VIEWER and unrelated User B) can read platform benchmark runs & traces
    r_run_b = await client.get(
        f"/api/v1/benchmarks/runs/{data['bench_a'].id}",
        headers={"Authorization": f"Bearer {tok_b}"},
    )
    assert r_run_b.status_code == 200, r_run_b.text
    r_run_gv = await client.get(
        f"/api/v1/benchmarks/runs/{data['bench_a'].id}",
        headers={"Authorization": f"Bearer {tok_gv}"},
    )
    assert r_run_gv.status_code == 200, r_run_gv.text
    from benchmark_apps.catalog import BenchmarkBugCatalog

    sample_bug_id = BenchmarkBugCatalog.get_all_bugs()[0].bug_id
    r_trace = await client.get(
        f"/api/v1/benchmarks/bugs/{sample_bug_id}/trace",
        headers={"Authorization": f"Bearer {tok_gv}"},
    )
    assert r_trace.status_code == 200, r_trace.text
    assert (
        await client.get(
            f"/api/v1/benchmarks/runs/{uuid.uuid4()}",
            headers={"Authorization": f"Bearer {tok_b}"},
        )
    ).status_code == 404

    # Global VIEWER blocked from triggering benchmarks (403)
    for ep in ("/api/v1/benchmarks/run", "/api/v1/benchmarks/runs"):
        r_post = await client.post(
            ep,
            json={"mode": "MODE_D_HYBRID"},
            headers={"Authorization": f"Bearer {tok_gv}"},
        )
        assert r_post.status_code == 403


@pytest.mark.asyncio
async def test_task_status_redis_down_fallback_and_ttl_aligned(
    client: AsyncClient, db_session: AsyncSession
):
    """WS2b item 2: Task owner TTL matches Celery result_expires and Redis-down path falls back cleanly."""
    from app.core.celery_app import celery_app

    assert getattr(permissions_mod, "_OWNER_TTL_SECONDS", None) == int(celery_app.conf.result_expires or 3600)

    data = await _seed_two_tenants(db_session)
    tok_a = create_access_token(subject=data["user_a"].id, token_version=data["user_a"].token_version)
    tok_b = create_access_token(subject=data["user_b"].id, token_version=data["user_b"].token_version)
    offline_task_id = f"redis-down-task-{uuid.uuid4().hex}"

    with patch("app.core.security.get_redis_client", return_value=None):
        await permissions_mod.record_task_owner(
            offline_task_id, owner_id=data["user_a"].id, project_id=data["proj_a"].id
        )
        r_owner = await client.get(
            f"/api/v1/tasks/{offline_task_id}",
            headers={"Authorization": f"Bearer {tok_a}"},
        )
        assert r_owner.status_code == 200
        r_other = await client.get(
            f"/api/v1/tasks/{offline_task_id}",
            headers={"Authorization": f"Bearer {tok_b}"},
        )
        assert r_other.status_code == 404


@pytest.mark.asyncio
async def test_project_developer_elevated_from_global_viewer_allowed_on_project_mutations(
    client: AsyncClient, db_session: AsyncSession
):
    """WS2b item 3 (Decision 1): global VIEWER with ProjectMember(DEVELOPER) is allowed on project mutations; global routes remain global-gated."""
    data = await _seed_two_tenants(db_session)
    elevated = User(
        email=f"gview_pdev_{uuid.uuid4().hex[:6]}@astra.local",
        hashed_password=get_password_hash("Pass123!"),
        full_name="Global Viewer Project Dev",
        role=UserRole.VIEWER,
        is_active=True,
        is_approved=True,
    )
    elevated_tester = User(
        email=f"gview_ptester_{uuid.uuid4().hex[:6]}@astra.local",
        hashed_password=get_password_hash("Pass123!"),
        full_name="Global Viewer Project Tester",
        role=UserRole.VIEWER,
        is_active=True,
        is_approved=True,
    )
    db_session.add_all([elevated, elevated_tester])
    await db_session.flush()
    db_session.add_all([
        ProjectMember(project_id=data["proj_a"].id, user_id=elevated.id, role=UserRole.DEVELOPER),
        ProjectMember(project_id=data["proj_a"].id, user_id=elevated_tester.id, role=UserRole.TESTER),
    ])
    await db_session.commit()

    tok_dev = create_access_token(subject=elevated.id, token_version=elevated.token_version)
    tok_tester = create_access_token(subject=elevated_tester.id, token_version=elevated_tester.token_version)
    h_dev = {"Authorization": f"Bearer {tok_dev}"}
    h_tester = {"Authorization": f"Bearer {tok_tester}"}

    prev_enabled = limiter.enabled
    limiter.enabled = False
    try:
        # Project-level DEVELOPER must NOT get 403/401 on project-scoped mutations
        for method, url, payload in [
            ("POST", f"/api/v1/projects/{data['proj_a'].id}/test-suites/generate", {"name": "Elevated Suite"}),
            ("POST", f"/api/v1/projects/{data['proj_a'].id}/test-suites/generate-advanced", {"preset": "BALANCED"}),
            ("POST", f"/api/v1/projects/{data['proj_a'].id}/test-runs", {"suite_id": str(data["suite_a"].id)}),
            ("POST", f"/api/v1/projects/{data['proj_a'].id}/analyze", {}),
            ("POST", f"/api/v1/generation-jobs/{data['gen_job_a'].id}/cancel", None),
            ("POST", f"/api/v1/test-runs/{data['run_a'].id}/cancel", None),
            ("POST", f"/api/v1/projects/{data['proj_a'].id}/defects/{data['defect_a'].id}/comments", {"message": "looks good"}),
        ]:
            resp = await client.request(method, url, json=payload, headers=h_dev)
            assert resp.status_code not in (401, 403), f"{method} {url} rejected project DEVELOPER: {resp.status_code} {resp.text}"

        # Project-level TESTER allowed on unit-tests/run (allowed_roles=[ADMIN, TESTER])
        from unittest.mock import AsyncMock

        with patch(
            "app.services.analyzer_service.run_project_unit_tests",
            new=AsyncMock(return_value={
                "total_tests": 1,
                "passed_tests": 1,
                "failed_tests": 0,
                "skipped_tests": 0,
                "pass_rate": 100.0,
                "line_coverage_percent": None,
                "skipped_generation_count": 0,
                "skipped_generation_reasons": [],
                "duration_ms": 1.0,
                "raw_stdout": "1 passed",
                "exit_code": 0,
            }),
        ):
            r_ut = await client.post(
                f"/api/v1/projects/{data['proj_a'].id}/unit-tests/run",
                headers=h_tester,
            )
            assert r_ut.status_code == 200, f"unit-tests/run rejected project TESTER: {r_ut.status_code} {r_ut.text}"

        with patch(
            "app.services.sandbox_server_service.SandboxServerService.stop_server",
            new=AsyncMock(return_value={"status": "STOPPED"}),
        ):
            r_stop = await client.post(
                f"/api/v1/projects/{data['proj_a'].id}/sandbox/stop",
                headers=h_dev,
            )
            assert r_stop.status_code == 200, f"sandbox/stop rejected project DEVELOPER: {r_stop.status_code} {r_stop.text}"

        # Non-project global routes still reject global VIEWER with 403
        assert (
            await client.post(
                "/api/v1/projects/",
                json={
                    "name": "No",
                    "repository_url": "https://github.com/example/no",
                    "language_framework": "PYTHON_FASTAPI",
                },
                headers=h_dev,
            )
        ).status_code == 403
        assert (
            await client.post("/api/v1/benchmarks/runs", json={"mode": "MODE_D_HYBRID"}, headers=h_dev)
        ).status_code == 403
        assert (
            await client.post("/api/v1/tasks/test", json={}, headers=h_dev)
        ).status_code == 403
    finally:
        limiter.enabled = prev_enabled


@pytest.mark.asyncio
async def test_redis_dead_host_admin_returns_503_quickly(
    client: AsyncClient, db_session: AsyncSession
):
    """WS2b item 8: Dead Redis host fails closed with 503 quickly using short connect/socket timeouts."""
    import time
    from app.core.config import settings
    from app.core import security as security_mod

    data = await _seed_two_tenants(db_session)
    tok_admin = create_access_token(subject=data["admin"].id, token_version=data["admin"].token_version)
    h_admin = {"Authorization": f"Bearer {tok_admin}"}

    prev_url = settings.REDIS_URL
    prev_client = security_mod._redis_client
    settings.REDIS_URL = "redis://192.0.2.1:6379/0"
    security_mod._redis_client = None
    try:
        t0 = time.monotonic()
        r_admin = await client.get("/api/v1/admin/users", headers=h_admin)
        elapsed_1 = time.monotonic() - t0
        assert r_admin.status_code == 503
        assert elapsed_1 < 2.5, f"Admin Redis outage took too long: {elapsed_1:.2f}s"

        t1 = time.monotonic()
        r_notif = await client.post(
            f"/api/v1/projects/{data['proj_a'].id}/notifications",
            json={
                "channel_type": "SLACK",
                "name": "Outage Hook",
                "target_url": "https://hooks.slack.com/services/T1/B1/SECRET",
            },
            headers=h_admin,
        )
        elapsed_2 = time.monotonic() - t1
        assert r_notif.status_code == 503
        assert elapsed_2 < 2.5, f"Project admin Redis outage took too long: {elapsed_2:.2f}s"
    finally:
        settings.REDIS_URL = prev_url
        security_mod._redis_client = prev_client


@pytest.mark.asyncio
async def test_notification_channels_mask_target_url_for_non_admin(
    client: AsyncClient, db_session: AsyncSession
):
    """WS2b item 9: Notification channel responses never leak target_url and strictly redact targets for non-ADMIN callers."""
    data = await _seed_two_tenants(db_session)
    secret_ch = NotificationChannelModel(
        project_id=data["proj_a"].id,
        channel_type="WEBHOOK",
        name="Secret Internal Hook",
        encrypted_target_url="enc_v1:https://internal.corp.local/hooks/secret-token-xyz",
    )
    db_session.add(secret_ch)
    await db_session.commit()

    tok_dev = create_access_token(subject=data["user_a"].id, token_version=data["user_a"].token_version)
    tok_admin = create_access_token(subject=data["admin"].id, token_version=data["admin"].token_version)

    r_dev = await client.get(
        f"/api/v1/projects/{data['proj_a'].id}/notifications",
        headers={"Authorization": f"Bearer {tok_dev}"},
    )
    assert r_dev.status_code == 200
    for ch in r_dev.json()["channels"]:
        assert "target_url" not in ch
        assert "encrypted_target_url" not in ch
        assert "secret-token-xyz" not in ch["masked_target"]
        assert "internal.corp.local" not in ch["masked_target"]
        assert ch["masked_target"] == "*****"

    r_admin = await client.get(
        f"/api/v1/projects/{data['proj_a'].id}/notifications",
        headers={"Authorization": f"Bearer {tok_admin}"},
    )
    assert r_admin.status_code == 200
    for ch in r_admin.json()["channels"]:
        assert "target_url" not in ch
        assert "secret-token-xyz" not in ch["masked_target"]
        assert "*****" in ch["masked_target"]
