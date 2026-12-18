"""WS8(6) permanent tests for core service/task/router flows and per-package coverage."""

import shutil
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.security import get_password_hash
from app.models.canonical import G2Defect, G2RepairJob
from app.models.domain import (
    AnalysisStage,
    AnalysisStatus,
    AuditLog,
    Base,
    DiscoveredEndpoint,
    FailureAnalysisModel,
    LanguageFramework,
    Project,
    ProjectAnalysis,
    TestCase as TestCaseModel,
    TestOutcome as TestOutcomeEnum,
    TestResult as TestResultModel,
    TestRun as TestRunModel,
    TestRunStatus as TestRunStatusEnum,
    TestSuite as TestSuiteModel,
    TestType as TestTypeEnum,
    User,
    UserRole,
)
from app.schemas.project import ProjectCreate, ProjectUpdate
from app.services import analyzer_service, execution_service, project_service


def _init_mini_git_repo(repo_dir: Path, files: dict[str, str]) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        fp = repo_dir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "ASTRA Test"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@astra.local"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "initial"], check=True, capture_output=True, env=env)
    sha = subprocess.check_output(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True, env=env).strip()
    return sha


@pytest.mark.asyncio
async def test_ws8_project_service_full_lifecycle(db_session: AsyncSession, admin_user: User, dev_user: User, viewer_user: User):
    payload = ProjectCreate(
        name="WS8 Lifecycle Proj",
        description="Coverage lifecycle",
        repository_url="https://github.com/acme/ws8-proj.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
    )
    created = await project_service.create_new_project(db_session, payload, dev_user)
    assert created.id is not None
    assert getattr(created, "webhook_secret", None)

    dev_items, dev_total = await project_service.get_accessible_projects(db_session, dev_user)
    assert dev_total >= 1 and any(p.id == created.id for p in dev_items)

    admin_items, admin_total = await project_service.get_accessible_projects(db_session, admin_user)
    assert admin_total >= 1 and any(p.id == created.id for p in admin_items)

    updated = await project_service.update_existing_project(
        db_session,
        created.id,
        ProjectUpdate(description="Updated desc", default_branch="develop"),
        dev_user,
    )
    assert updated.description == "Updated desc"
    assert updated.default_branch == "develop"

    # Unrelated user cannot update or set repo token
    with pytest.raises(HTTPException) as exc_upd:
        await project_service.update_existing_project(
            db_session, created.id, ProjectUpdate(name="Hack"), viewer_user
        )
    assert exc_upd.value.status_code in (403, 404)

    with pytest.raises(HTTPException) as exc_bad_tok:
        await project_service.set_project_repo_token(db_session, created, "bad\ntoken", dev_user)
    assert exc_bad_tok.value.status_code == 400

    with pytest.raises(HTTPException) as exc_tok_perm:
        await project_service.set_project_repo_token(db_session, created, "ghp_validtoken1234", viewer_user)
    assert exc_tok_perm.value.status_code == 403

    tok_proj = await project_service.set_project_repo_token(db_session, created, "ghp_validtoken1234", dev_user)
    assert tok_proj.repo_access_token_encrypted is not None
    cleared_proj = await project_service.clear_project_repo_token(db_session, created, dev_user)
    assert cleared_proj.repo_access_token_encrypted is None

    # Member assignment / role update / bulk team / deletion (Admin only)
    with pytest.raises(HTTPException) as exc_mem:
        await project_service.assign_project_member(db_session, created.id, viewer_user.id, UserRole.TESTER, dev_user)
    assert exc_mem.value.status_code == 403

    with pytest.raises(HTTPException) as exc_missing_user:
        await project_service.assign_project_member(db_session, created.id, uuid.uuid4(), UserRole.TESTER, admin_user)
    assert exc_missing_user.value.status_code == 404

    m1 = await project_service.assign_project_member(db_session, created.id, viewer_user.id, UserRole.VIEWER, admin_user)
    assert m1.role == UserRole.VIEWER
    m1_up = await project_service.assign_project_member(db_session, created.id, viewer_user.id, UserRole.TESTER, admin_user)
    assert m1_up.role == UserRole.TESTER

    members = await project_service.get_project_members(db_session, created.id, dev_user)
    assert len(members) == 1

    await project_service.remove_project_member(db_session, created.id, viewer_user.id, admin_user)
    assert await project_service.get_project_members(db_session, created.id, dev_user) == []

    bulk = await project_service.set_project_team(
        db_session,
        created.id,
        [{"user_id": viewer_user.id, "role": UserRole.DEVELOPER}],
        admin_user,
    )
    assert len(bulk) == 1 and bulk[0].role == UserRole.DEVELOPER

    await project_service.delete_project_by_id(db_session, created.id, dev_user)
    remaining, _ = await project_service.get_accessible_projects(db_session, dev_user)
    assert all(p.id != created.id for p in remaining)


@pytest.mark.asyncio
async def test_ws8_execution_service_suite_run_pagination_and_cancel(
    db_session: AsyncSession, dev_user: User, monkeypatch
):
    proj = Project(
        name="WS8 Exec Proj",
        repository_url="https://github.com/acme/ws8-exec.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=dev_user.id,
    )
    db_session.add(proj)
    await db_session.commit()
    await db_session.refresh(proj)

    # No analysis -> 400
    with pytest.raises(HTTPException) as exc_no_an:
        await execution_service.generate_synthetic_suite(db_session, proj.id, None, dev_user)
    assert exc_no_an.value.status_code == 400

    analysis = ProjectAnalysis(
        project_id=proj.id,
        repository_url=proj.repository_url,
        branch="main",
        status=AnalysisStatus.COMPLETED,
        current_stage=AnalysisStage.FINISHED,
        commit_sha="a" * 40,
    )
    db_session.add(analysis)
    await db_session.commit()
    await db_session.refresh(analysis)

    # Zero endpoints -> 400
    with pytest.raises(HTTPException) as exc_no_ep:
        await execution_service.generate_synthetic_suite(db_session, proj.id, "Empty Suite", dev_user)
    assert exc_no_ep.value.status_code == 400

    ep = DiscoveredEndpoint(
        analysis_id=analysis.id,
        method="GET",
        path="/items/{item_id}",
        function_name="get_item",
        parameters=[{"name": "item_id", "in": "path", "type": "int"}],
        framework="PYTHON_FASTAPI",
        confidence=0.95,
        file_path="app/main.py",
        line_number=10,
    )
    db_session.add(ep)
    await db_session.commit()

    suite = await execution_service.generate_synthetic_suite(db_session, proj.id, "WS8 Generated Suite", dev_user)
    assert suite.total_cases > 0

    suites, suite_total = await execution_service.get_project_test_suites(db_session, proj.id, dev_user)
    assert suite_total == 1 and suites[0].id == suite.id

    with pytest.raises(HTTPException) as exc_missing_suite:
        await execution_service.trigger_test_run(db_session, proj.id, uuid.uuid4(), "https://example.com", "/health", dev_user)
    assert exc_missing_suite.value.status_code == 404

    fake_dispatch = AsyncMock(return_value="task-123")
    monkeypatch.setattr("app.core.celery_dispatch.dispatch_task", fake_dispatch)

    run = await execution_service.trigger_test_run(
        db_session, proj.id, suite.id, "https://example.com", "/health", dev_user, use_sandbox_server=False
    )
    assert run.target_environment["environment_type"] == "EXTERNAL"
    assert run.target_environment["verify_ssl"] is True
    assert fake_dispatch.await_count == 1

    # Sandbox stopped -> 400; sandbox RUNNING -> LOCAL_SANDBOX strict allowlist
    monkeypatch.setattr(
        "app.services.sandbox_server_service.SandboxServerService.get_server_status",
        lambda _pid: {"status": "STOPPED"},
    )
    with pytest.raises(HTTPException) as exc_sb_stopped:
        await execution_service.trigger_test_run(
            db_session, proj.id, suite.id, None, "/health", dev_user, use_sandbox_server=True
        )
    assert exc_sb_stopped.value.status_code == 400

    monkeypatch.setattr(
        "app.services.sandbox_server_service.SandboxServerService.get_server_status",
        lambda _pid: {"status": "RUNNING", "internal_url": "http://host.docker.internal:20500", "port": 20500},
    )
    sb_run = await execution_service.trigger_test_run(
        db_session, proj.id, suite.id, None, "/health", dev_user, use_sandbox_server=True
    )
    assert sb_run.target_environment["environment_type"] == "LOCAL_SANDBOX"
    assert sb_run.target_environment["allowed_networks"] == ["host.docker.internal:20500"]

    runs, run_total = await execution_service.get_project_test_runs(db_session, proj.id, dev_user)
    assert run_total == 2

    tc = TestCaseModel(suite_id=suite.id, name="tc_get_item", test_type=TestTypeEnum.HAPPY_PATH, execution_order=1, specification={})
    db_session.add(tc)
    await db_session.flush()
    tr = TestResultModel(
        test_run_id=sb_run.id,
        test_case_id=tc.id,
        endpoint="/items/{item_id}",
        method="GET",
        test_type=TestTypeEnum.HAPPY_PATH,
        outcome=TestOutcomeEnum.PASS,
        status_code=200,
    )
    db_session.add(tr)
    await db_session.commit()

    results, res_total = await execution_service.get_test_run_results(db_session, sb_run.id, dev_user)
    assert res_total == 1 and results[0].id == tr.id

    cancelled = await execution_service.cancel_test_run(db_session, sb_run.id, dev_user)
    assert cancelled.status == TestRunStatusEnum.CANCELLED
    cancelled_again = await execution_service.cancel_test_run(db_session, sb_run.id, dev_user)
    assert cancelled_again.status == TestRunStatusEnum.CANCELLED


@pytest.mark.asyncio
async def test_ws8_analyzer_service_and_tasks_pipeline_real_flow(
    db_session: AsyncSession, dev_user: User, tmp_path: Path, monkeypatch
):
    proj = Project(
        name="WS8 Analyzer Proj",
        repository_url="https://github.com/acme/ws8-analyzer.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=dev_user.id,
    )
    db_session.add(proj)
    await db_session.commit()
    await db_session.refresh(proj)

    fake_dispatch = AsyncMock(return_value="an-task-1")
    monkeypatch.setattr("app.core.celery_dispatch.dispatch_task", fake_dispatch)

    queued_analysis = await analyzer_service.trigger_project_analysis(db_session, proj.id, "main", dev_user)
    assert queued_analysis.status == AnalysisStatus.QUEUED
    assert fake_dispatch.await_count == 1

    # Seed a local FastAPI mini git repo and run execute_analysis_pipeline directly against a temp sqlite DB
    src_repo = tmp_path / "src_fastapi_repo"
    head_sha = _init_mini_git_repo(
        src_repo,
        {
            "requirements.txt": "fastapi==0.168.3\n",
            "app/service.py": "def divide(a: int, b: int) -> float:\n    return a / b\n",
            "app/main.py": (
                "from fastapi import APIRouter\n"
                "from app.service import divide\n"
                "router = APIRouter()\n"
                "@router.get('/divide/{a}/{b}')\n"
                "def api_divide(a: int, b: int):\n"
                "    return {'result': divide(a, b)}\n"
            ),
        },
    )

    pipeline_db_path = tmp_path / "pipeline.db"
    pipeline_url = f"sqlite+aiosqlite:///{pipeline_db_path}"
    p_engine = create_async_engine(pipeline_url, echo=False, poolclass=NullPool)
    async with p_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    PSession = async_sessionmaker(bind=p_engine, class_=AsyncSession, expire_on_commit=False)
    p_proj_id = uuid.uuid4()
    p_analysis_id = uuid.uuid4()
    async with PSession() as ps:
        u = User(
            id=uuid.uuid4(),
            email="pipeline@astra.local",
            hashed_password=get_password_hash("StrongPassword!123"),
            full_name="Pipeline",
            role=UserRole.DEVELOPER,
            is_active=True,
            is_approved=True,
        )
        p_proj = Project(
            id=p_proj_id,
            name="PipelineProj",
            repository_url="https://github.com/acme/pipeline-repo.git",
            default_branch="main",
            language_framework=LanguageFramework.PYTHON_FASTAPI,
            owner_id=u.id,
        )
        p_an = ProjectAnalysis(
            id=p_analysis_id,
            project_id=p_proj_id,
            repository_url="https://github.com/acme/pipeline-repo.git",
            branch="main",
            status=AnalysisStatus.QUEUED,
            current_stage=AnalysisStage.CLONING,
        )
        ps.add_all([u, p_proj, p_an])
        await ps.commit()
    await p_engine.dispose()

    from app.tasks import analyzer_tasks

    def _fake_clone(self, repository_url, destination_dir, **kwargs):
        shutil.copytree(src_repo, destination_dir, dirs_exist_ok=True)
        return SimpleNamespace(commit_sha=head_sha, branch="main")

    monkeypatch.setattr(analyzer_tasks, "create_async_engine", lambda *a, **kw: create_async_engine(pipeline_url, echo=False, poolclass=NullPool))
    monkeypatch.setattr(analyzer_tasks.GitRepoCloner, "clone", _fake_clone)

    await analyzer_tasks.execute_analysis_pipeline(str(p_analysis_id))

    verify_engine = create_async_engine(pipeline_url, echo=False, poolclass=NullPool)
    VSession = async_sessionmaker(bind=verify_engine, class_=AsyncSession, expire_on_commit=False)
    async with VSession() as vs:
        done_an = (await vs.execute(select(ProjectAnalysis).where(ProjectAnalysis.id == p_analysis_id))).scalar_one()
        assert done_an.status == AnalysisStatus.COMPLETED
        assert done_an.current_stage == AnalysisStage.FINISHED
        assert done_an.endpoint_count >= 1
        assert done_an.scanned_files_count >= 2
        eps = (await vs.execute(select(DiscoveredEndpoint).where(DiscoveredEndpoint.analysis_id == p_analysis_id))).scalars().all()
        assert any("/divide/{a}/{b}" in ep.path for ep in eps)

        # Verify redelivered task while RUNNING marks FAILED (worker lost)
        redeliv_id = uuid.uuid4()
        vs.add(
            ProjectAnalysis(
                id=redeliv_id,
                project_id=p_proj_id,
                repository_url="https://github.com/acme/pipeline-repo.git",
                branch="main",
                status=AnalysisStatus.RUNNING,
                current_stage=AnalysisStage.CLONING,
            )
        )
        await vs.commit()

    await analyzer_tasks.execute_analysis_pipeline(str(redeliv_id))
    async with VSession() as vs:
        redeliv_an = (await vs.execute(select(ProjectAnalysis).where(ProjectAnalysis.id == redeliv_id))).scalar_one()
        assert redeliv_an.status == AnalysisStatus.FAILED
        assert "worker lost" in (redeliv_an.error_message or "")
    await verify_engine.dispose()

    # Now exercise analyzer_service read/unit/reset helpers using SCRATCH_BASE_DIR = tmp_path/scratch
    scratch_root = tmp_path / "scratch"
    proj_ws = scratch_root / str(proj.id)
    shutil.copytree(src_repo, proj_ws)
    monkeypatch.setattr(analyzer_service, "SCRATCH_BASE_DIR", scratch_root)

    # Completed analysis in db_session with 1 endpoint
    done_db_an = ProjectAnalysis(
        project_id=proj.id,
        repository_url=proj.repository_url,
        branch="main",
        status=AnalysisStatus.COMPLETED,
        current_stage=AnalysisStage.FINISHED,
        knowledge_graph={"nodes": [{"id": "n1"}], "edges": []},
    )
    db_session.add(done_db_an)
    await db_session.flush()
    db_session.add(
        DiscoveredEndpoint(
            analysis_id=done_db_an.id,
            method="GET",
            path="/divide/{a}/{b}",
            function_name="api_divide",
            parameters=[],
            framework="PYTHON_FASTAPI",
            confidence=0.9,
            file_path="app/main.py",
            line_number=4,
        )
    )
    await db_session.commit()

    eps_list, ep_cnt = await analyzer_service.get_analysis_endpoints(db_session, proj.id, dev_user)
    assert ep_cnt == 1 and eps_list[0].path == "/divide/{a}/{b}"
    kg = await analyzer_service.get_analysis_graph(db_session, proj.id, dev_user)
    assert len(kg["nodes"]) == 1
    fns = await analyzer_service.get_analysis_functions(db_session, proj.id, dev_user)
    assert any("divide" in (f.get("qualified_name") or f.get("function_name") or f.get("name") or "") for f in fns)

    fake_unit_exec = SimpleNamespace(
        total_tests=1,
        passed_tests=0,
        failed_tests=1,
        skipped_tests=0,
        duration_ms=12.5,
        pass_rate=0.0,
        line_coverage_percent=80.0,
        generation_scope="contract_smoke",
        skipped_generation_count=0,
        skipped_generation_reasons=[],
        test_outcomes=[
            {
                "nodeid": "tests/generated/astra/test_unit_astra.py::test_divide_zero",
                "outcome": "failed",
                "duration": 0.01,
                "crash_message": "ZeroDivisionError: division by zero",
            }
        ],
        raw_stdout="1 failed",
        exit_code=1,
    )
    with patch("engine.execution.unit_test_executor.UnitTestExecutor.run_prepared_tests", return_value=fake_unit_exec):
        res_ut = await analyzer_service.run_project_unit_tests(db_session, proj.id, dev_user)
    assert res_ut["failed_tests"] == 1
    assert res_ut["using_edited_test_file"] is False

    # Sandbox outage raises HTTP 503 and persists FAILED run
    from engine.execution.sandbox_client import SandboxUnavailableError

    with patch(
        "engine.execution.unit_test_executor.UnitTestExecutor.run_prepared_tests",
        side_effect=SandboxUnavailableError("runner down"),
    ):
        with pytest.raises(HTTPException) as exc_sb_ut:
            await analyzer_service.run_project_unit_tests(db_session, proj.id, dev_user)
    assert exc_sb_ut.value.status_code == 503

    reset_info = await analyzer_service.reset_generated_unit_tests(db_session, proj.id, dev_user)
    assert reset_info["status"] == "RESET" and reset_info["deleted_file"] is True


@pytest.mark.asyncio
async def test_ws8_repair_api_error_branches_and_bridge(
    client, db_session: AsyncSession, dev_user: User, dev_headers: dict, tmp_path: Path, monkeypatch
):
    from app.api.v1 import repair as repair_api

    proj = Project(
        name="WS8 Repair Flows",
        repository_url="https://github.com/acme/ws8-repair.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=dev_user.id,
    )
    db_session.add(proj)
    await db_session.commit()
    await db_session.refresh(proj)

    scratch_root = tmp_path / "repair_scratch"
    repo_dir = scratch_root / str(proj.id)
    _init_mini_git_repo(
        repo_dir,
        {
            "app/service.py": "def divide(a: int, b: int) -> float:\n    return a / b\n",
            "tests/test_app.py": "from app.service import divide\ndef test_div_zero():\n    assert divide(1, 0) == 0\n",
        },
    )
    monkeypatch.setattr(repair_api, "SCRATCH_BASE_DIR", scratch_root)

    # 1. Missing workspace branch on bridged FailureAnalysisModel
    ts = TestSuiteModel(project_id=proj.id, name="Bridge Suite", total_cases=1, version="1.0.0")
    db_session.add(ts)
    await db_session.flush()
    tc = TestCaseModel(suite_id=ts.id, name="test_div_zero", test_type=TestTypeEnum.HAPPY_PATH, execution_order=1, specification={"nodeid": "tests/test_app.py::test_div_zero"})
    db_session.add(tc)
    await db_session.flush()
    trun = TestRunModel(project_id=proj.id, suite_id=ts.id, status=TestRunStatusEnum.FAILED, total_tests=1, failed_tests=1, triggered_by=dev_user.id)
    db_session.add(trun)
    await db_session.flush()
    tres = TestResultModel(
        test_run_id=trun.id,
        test_case_id=tc.id,
        endpoint="test_div_zero",
        method="UNIT",
        test_type=TestTypeEnum.HAPPY_PATH,
        outcome=TestOutcomeEnum.FAIL,
        request_data={"nodeid": "tests/test_app.py::test_div_zero"},
    )
    db_session.add(tres)
    await db_session.flush()
    fa_no_ws = FailureAnalysisModel(
        project_id=proj.id,
        run_id=trun.id,
        test_result_id=str(tres.id),
        test_case_id=str(tc.id),
        category="BUG",
        summary="ZeroDivisionError in divide",
        error_message="ZeroDivisionError: division by zero",
        failing_file="app/service.py",
        failing_line=2,
        failing_function="divide",
        fingerprint="a" * 40,
    )
    # 2. Missing target file branch via G2Defect
    d_missing_file = G2Defect(
        project_id=proj.id,
        defect_key="DEF-NOFILE",
        title="ZeroDivisionError missing file",
        description="ZeroDivisionError: division by zero\nLocation: app/nonexistent.py:2",
        severity="MAJOR",
        priority="P2",
        status="NEW",
        source="AUTOMATED_ANALYSIS",
    )
    # 3. Missing failing nodeid branch
    d_no_nodeid = G2Defect(
        project_id=proj.id,
        defect_key="DEF-NONODE",
        title="ZeroDivisionError no nodeid",
        description="ZeroDivisionError: division by zero\nLocation: app/service.py:2",
        severity="MAJOR",
        priority="P2",
        status="NEW",
        source="AUTOMATED_ANALYSIS",
    )
    db_session.add_all([fa_no_ws, d_missing_file, d_no_nodeid])
    await db_session.commit()

    r_missing_file = await client.post(f"/api/v1/repair/defects/{d_missing_file.id}/trigger", headers=dev_headers)
    assert r_missing_file.status_code == 201
    assert r_missing_file.json()["status"] == "FAILED"
    assert "not found inside cloned repository workspace" in (r_missing_file.json()["failure_reason"] or "")

    r_no_nodeid = await client.post(f"/api/v1/repair/defects/{d_no_nodeid.id}/trigger", headers=dev_headers)
    assert r_no_nodeid.status_code == 201
    assert r_no_nodeid.json()["status"] == "FAILED"
    assert "no failing pytest node id" in (r_no_nodeid.json()["failure_reason"] or "")

    # 4. Ineligible defect (LOW severity)
    d_inelig = G2Defect(
        project_id=proj.id,
        defect_key="DEF-INELIG",
        title="Minor cosmetic issue",
        description="SyntaxError: bad syntax\nLocation: app/service.py:1",
        severity="LOW",
        priority="P4",
        status="NEW",
        source="MANUAL",
    )
    db_session.add(d_inelig)
    await db_session.commit()
    r_inelig = await client.post(f"/api/v1/repair/defects/{d_inelig.id}/trigger", headers=dev_headers)
    assert r_inelig.status_code == 201
    assert r_inelig.json()["status"] == "FAILED"

    # 5. Missing workspace on bridged FailureAnalysisModel
    monkeypatch.setattr(repair_api, "SCRATCH_BASE_DIR", tmp_path / "empty_scratch")
    r_no_ws = await client.post(f"/api/v1/repair/defects/{fa_no_ws.id}/trigger", headers=dev_headers)
    assert r_no_ws.status_code == 201
    assert r_no_ws.json()["status"] == "FAILED"
    assert "No cloned git repository workspace found" in (r_no_ws.json()["failure_reason"] or "")
    r_cands_empty = await client.get(f"/api/v1/repair/defects/{fa_no_ws.id}/candidates", headers=dev_headers)
    assert r_cands_empty.status_code == 200 and r_cands_empty.json() == []
