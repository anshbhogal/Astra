import os
import uuid
from pathlib import Path
from typing import Any, Dict, Tuple, List, Optional
from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func

from app.models.domain import ProjectAnalysis, DiscoveredEndpoint, User, AuditLog, AnalysisStatus, AnalysisStage
from app.services.project_service import get_project_by_id
from engine.analyzer.repo_cloner import redact_url, validate_repository_url


SCRATCH_BASE_DIR = Path(os.environ.get("ASTRA_SCRATCH_DIR", "/app/scratch"))


async def trigger_project_analysis(
    db: AsyncSession, project_id: uuid.UUID, branch_override: Optional[str], current_user: User
) -> ProjectAnalysis:
    project = await get_project_by_id(db, project_id, current_user)
    try:
        validate_repository_url(project.repository_url)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Analysis rejected due to invalid repository URL: {redact_url(str(exc))}",
        ) from exc

    target_branch = branch_override or project.default_branch

    # Create new analysis snapshot record in QUEUED status
    analysis = ProjectAnalysis(
        project_id=project.id,
        repository_url=project.repository_url,
        branch=target_branch,
        status=AnalysisStatus.QUEUED,
        current_stage=AnalysisStage.CLONING,
        progress_percent=0,
        scanned_files_count=0,
        parsed_files_count=0,
        endpoint_count=0,
        graph_node_count=0,
        graph_edge_count=0,
        knowledge_graph={"nodes": [], "edges": []},
        analyzer_version="2.0.0"
    )
    db.add(analysis)
    await db.flush()

    audit_entry = AuditLog(
        actor_id=current_user.id,
        action="ANALYSIS_TRIGGERED",
        resource_type="PROJECT_ANALYSIS",
        resource_id=str(analysis.id),
        details={"project_id": str(project.id), "branch": target_branch}
    )
    db.add(audit_entry)
    await db.commit()
    await db.refresh(analysis)

    # Dispatch Celery background task via shared dispatch_task() (503 on broker failure)
    from app.tasks.analyzer_tasks import run_project_analysis_task
    from app.core.celery_dispatch import dispatch_task
    await dispatch_task(
        run_project_analysis_task,
        str(analysis.id),
        db=db,
        record=analysis,
        failed_status=AnalysisStatus.FAILED,
        owner_id=current_user.id,
        project_id=project.id,
    )

    return analysis


async def get_latest_project_analysis(
    db: AsyncSession, project_id: uuid.UUID, current_user: User
) -> Optional[ProjectAnalysis]:
    await get_project_by_id(db, project_id, current_user) # enforce access control

    stmt = (
        select(ProjectAnalysis)
        .where(ProjectAnalysis.project_id == project_id)
        .order_by(ProjectAnalysis.created_at.desc())
        .limit(1)
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def get_analysis_endpoints(
    db: AsyncSession, project_id: uuid.UUID, current_user: User, page: int = 1, page_size: int = 50
) -> Tuple[List[DiscoveredEndpoint], int]:
    await get_project_by_id(db, project_id, current_user)
    
    # 1. Prefer latest completed analysis with discovered endpoints
    stmt_comp = (
        select(ProjectAnalysis)
        .where(ProjectAnalysis.project_id == project_id)
        .where(ProjectAnalysis.status.in_([AnalysisStatus.COMPLETED, AnalysisStatus.COMPLETED_WITH_WARNINGS]))
        .order_by(ProjectAnalysis.created_at.desc())
        .limit(1)
    )
    res_comp = await db.execute(stmt_comp)
    analysis = res_comp.scalar_one_or_none()

    if not analysis:
        analysis = await get_latest_project_analysis(db, project_id, current_user)

    if not analysis:
        return [], 0

    page = max(1, page)
    page_size = max(1, min(page_size, 200))
    offset = (page - 1) * page_size

    count_stmt = select(func.count(DiscoveredEndpoint.id)).where(DiscoveredEndpoint.analysis_id == analysis.id)
    total = (await db.execute(count_stmt)).scalar_one()

    stmt = (
        select(DiscoveredEndpoint)
        .where(DiscoveredEndpoint.analysis_id == analysis.id)
        .order_by(DiscoveredEndpoint.path.asc(), DiscoveredEndpoint.method.asc())
        .offset(offset)
        .limit(page_size)
    )
    items = (await db.execute(stmt)).scalars().all()
    return list(items), total


async def get_analysis_graph(
    db: AsyncSession, project_id: uuid.UUID, current_user: User
) -> dict:
    await get_project_by_id(db, project_id, current_user)
    
    # 1. Prefer completed analysis with populated knowledge graph
    stmt_comp = (
        select(ProjectAnalysis)
        .where(ProjectAnalysis.project_id == project_id)
        .where(ProjectAnalysis.status.in_([AnalysisStatus.COMPLETED, AnalysisStatus.COMPLETED_WITH_WARNINGS]))
        .order_by(ProjectAnalysis.created_at.desc())
        .limit(1)
    )
    res_comp = await db.execute(stmt_comp)
    analysis = res_comp.scalar_one_or_none()

    if not analysis or not analysis.knowledge_graph or not analysis.knowledge_graph.get("nodes"):
        analysis = await get_latest_project_analysis(db, project_id, current_user)

    if not analysis or not analysis.knowledge_graph:
        return {"nodes": [], "edges": []}

    return analysis.knowledge_graph


async def get_analysis_functions(
    db: AsyncSession, project_id: uuid.UUID, current_user: User
) -> List[dict]:
    project = await get_project_by_id(db, project_id, current_user)
    analysis = await get_latest_project_analysis(db, project_id, current_user)
    
    # 1. Check if cached in knowledge_graph
    if analysis and analysis.knowledge_graph and "functions" in analysis.knowledge_graph:
        return analysis.knowledge_graph["functions"]

    # 2. Extract dynamically from repo directory
    import os
    repo_dir = None
    candidates = [
        str(SCRATCH_BASE_DIR / str(project.id)),
        f"/app/workspaces/{project.id}/repository",
        str(SCRATCH_BASE_DIR / "lecturerag") if "lecturerag" in project.repository_url.lower() else None
    ]
    for c in candidates:
        if c and os.path.exists(c):
            repo_dir = c
            break

    if not repo_dir:
        # Clone repo to scratch if needed
        scratch_dir = str(SCRATCH_BASE_DIR / str(project.id))
        from engine.analyzer.repo_cloner import GitRepoCloner
        from app.core.webhook_crypto import decrypt_repo_access_token
        cloner = GitRepoCloner()
        try:
            repo_token = decrypt_repo_access_token(project.repo_access_token_encrypted)
            clone_kwargs: Dict[str, Any] = {"branch": project.default_branch}
            if repo_token:
                clone_kwargs["access_token"] = repo_token
            cloner.clone(
                project.repository_url,
                scratch_dir,
                **clone_kwargs,
            )
            repo_dir = scratch_dir
        except Exception:
            return []

    from engine.analyzer.function_extractor import FunctionExtractor
    contracts = FunctionExtractor.extract_from_directory(repo_dir)
    func_dicts = [c.to_dict() for c in contracts]

    # Cache in analysis if exists
    if analysis:
        kg = dict(analysis.knowledge_graph or {})
        kg["functions"] = func_dicts
        kg["function_count"] = len(func_dicts)
        analysis.knowledge_graph = kg
        await db.commit()

    return func_dicts


def detect_unit_test_origin(
    repo_dir: str,
    nodeid: str,
    generated_sha256: Optional[str] = None,
    preexisting_user_paths: Optional[set] = None,
) -> str:
    """
    Classify a unit test failure as GENERATED only when its current SHA-256 matches the
    DB-recorded hash written when ASTRA synthesized it; otherwise classify as USER.
    """
    import hashlib as _hl
    from pathlib import Path as _Path

    rel_file = (nodeid or "").split("::", 1)[0].replace("\\", "/").lstrip("./")
    if not (rel_file.startswith("tests/generated/") or rel_file == "tests/generated/astra/test_unit_astra.py"):
        return "USER"
    if preexisting_user_paths and rel_file in preexisting_user_paths:
        return "USER"
    if not generated_sha256:
        return "USER"

    target_p = _Path(repo_dir) / rel_file
    if not target_p.is_file():
        return "USER"
    actual_sha = _hl.sha256(target_p.read_bytes()).hexdigest()
    return "GENERATED" if actual_sha == generated_sha256 else "USER"


def _resolve_or_clone_unit_test_repo(project: Any) -> str:
    """Resolve an existing local workspace for unit tests or clone the project repository."""
    candidates = [
        str(SCRATCH_BASE_DIR / str(project.id)),
        f"/app/workspaces/{project.id}/repository",
        str(SCRATCH_BASE_DIR / "lecturerag") if "lecturerag" in project.repository_url.lower() else None,
    ]
    for candidate in candidates:
        if candidate and os.path.exists(candidate):
            return candidate

    scratch_dir = str(SCRATCH_BASE_DIR / str(project.id))
    from engine.analyzer.repo_cloner import GitRepoCloner
    from app.core.webhook_crypto import decrypt_repo_access_token

    cloner = GitRepoCloner()
    repo_token = decrypt_repo_access_token(project.repo_access_token_encrypted)
    clone_kwargs: Dict[str, Any] = {"branch": project.default_branch}
    if repo_token:
        clone_kwargs["access_token"] = repo_token
    cloner.clone(project.repository_url, scratch_dir, **clone_kwargs)
    return scratch_dir


async def _prepare_unit_test_suite(
    db: AsyncSession,
    project: Any,
    analysis: Optional[ProjectAnalysis],
    repo_dir: str,
    contracts: list,
):
    """Synthesize or preserve edited unit tests and record the generated SHA-256 before execution."""
    import hashlib as _hl
    from app.models.domain import TestSuite
    from engine.execution.unit_test_executor import UnitTestExecutor

    existing_suite = (
        await db.execute(
            select(TestSuite).where(
                TestSuite.project_id == project.id,
                TestSuite.name == "Multi-Layer Unit Test Suite",
            )
        )
    ).scalar_one_or_none()

    gen_rel = "tests/generated/astra/test_unit_astra.py"
    gen_path = Path(repo_dir) / gen_rel
    stored_sha = existing_suite.generated_test_sha256 if existing_suite else None
    preexisting_user_paths: set = set()
    reuse_existing = False
    generated_file_sha: Optional[str] = stored_sha

    if gen_path.is_file():
        actual_sha = _hl.sha256(gen_path.read_bytes()).hexdigest()
        if stored_sha:
            if actual_sha != stored_sha:
                reuse_existing = True
        else:
            preexisting_user_paths.add(gen_rel)
            reuse_existing = True
            generated_file_sha = None

    gen_test_file, synth_skipped_count, synth_skipped_reasons = UnitTestExecutor.prepare_repo_tests(
        repo_dir,
        contracts,
        reuse_existing_test_file=reuse_existing,
    )
    if not reuse_existing and gen_path.is_file():
        generated_file_sha = _hl.sha256(gen_path.read_bytes()).hexdigest()
        if not existing_suite:
            existing_suite = TestSuite(
                project_id=project.id,
                analysis_id=analysis.id if analysis else None,
                name="Multi-Layer Unit Test Suite",
                description="Contract and smoke invariant checks synthesized from AST signatures and annotations.",
                total_cases=0,
                version="1.0.0",
                is_immutable=True,
                generated_test_sha256=generated_file_sha,
            )
            db.add(existing_suite)
        else:
            existing_suite.generated_test_sha256 = generated_file_sha
        await db.commit()

    return (
        gen_test_file,
        synth_skipped_count,
        synth_skipped_reasons,
        reuse_existing,
        generated_file_sha,
        preexisting_user_paths,
    )


def _commit_generated_unit_tests(repo_dir: str) -> None:
    """Commit newly generated unit tests inside the scratch git repo when present."""
    import subprocess as _sub

    repo_path_obj = Path(repo_dir)
    dot_git_dir = repo_path_obj / ".git"
    if not dot_git_dir.is_dir():
        return
    clean_git_env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null" if os.name != "nt" else os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    base_git = [
        "git",
        "-c", "core.fsmonitor=false",
        "-c", "core.hooksPath=/dev/null",
        "-c", "protocol.ext.allow=never",
        f"--git-dir={dot_git_dir}",
        f"--work-tree={repo_path_obj}",
    ]
    _sub.run(
        [*base_git, "add", "--", "tests/generated/astra/conftest.py", "tests/generated/astra/test_unit_astra.py"],
        capture_output=True, env=clean_git_env,
    )
    _sub.run(
        [*base_git, "-c", "user.name=ASTRA Unit", "-c", "user.email=astra@local", "commit", "-m", "Add ASTRA generated unit test suite"],
        capture_output=True, env=clean_git_env,
    )


async def _record_unit_test_sandbox_failure(
    db: AsyncSession,
    project: Any,
    analysis: Optional[ProjectAnalysis],
    current_user: User,
    exc: Exception,
) -> None:
    """Persist a FAILED TestRun when the sandbox runner cannot execute unit tests."""
    from app.models.domain import TestSuite, TestRun, TestRunStatus, utc_now

    stmt_suite = select(TestSuite).where(
        TestSuite.project_id == project.id,
        TestSuite.name == "Multi-Layer Unit Test Suite",
    )
    suite = (await db.execute(stmt_suite)).scalar_one_or_none()
    if not suite:
        suite = TestSuite(
            project_id=project.id,
            analysis_id=analysis.id if analysis else None,
            name="Multi-Layer Unit Test Suite",
            description="Autonomous spec-grounded invariant and boundary unit test suite.",
            total_cases=0,
            version="1.0.0",
            is_immutable=True,
        )
        db.add(suite)
        await db.flush()

    failed_run = TestRun(
        project_id=project.id,
        suite_id=suite.id,
        status=TestRunStatus.FAILED,
        total_tests=0,
        passed_tests=0,
        failed_tests=0,
        error_tests=0,
        duration_ms=0.0,
        error_message=str(exc),
        target_environment={"type": "SANDBOX_UNIT", "framework": "pytest", "isolation": "0_EGRESS"},
        triggered_by=current_user.id,
        completed_at=utc_now(),
    )
    db.add(failed_run)
    await db.commit()


async def _persist_unit_test_execution(
    db: AsyncSession,
    project: Any,
    analysis: Optional[ProjectAnalysis],
    current_user: User,
    repo_dir: str,
    exec_result: Any,
    reuse_existing: bool,
    generated_file_sha: Optional[str],
    preexisting_user_paths: set,
) -> None:
    """Persist unit test suite, cases, run outcomes, and failure analysis rows."""
    if analysis:
        kg = dict(analysis.knowledge_graph or {})
        kg["latest_unit_run"] = {
            "total_tests": exec_result.total_tests,
            "passed_tests": exec_result.passed_tests,
            "failed_tests": exec_result.failed_tests,
            "duration_ms": exec_result.duration_ms,
            "exit_code": exec_result.exit_code,
            "test_outcomes": exec_result.test_outcomes,
        }
        analysis.knowledge_graph = kg

    try:
        from app.models.domain import (
            TestSuite, TestCase, TestRun, TestResult, TestRunStatus, TestOutcome, TestType, utc_now
        )
        stmt_suite = select(TestSuite).where(
            TestSuite.project_id == project.id,
            TestSuite.name == "Multi-Layer Unit Test Suite",
        )
        suite = (await db.execute(stmt_suite)).scalar_one_or_none()
        if not suite:
            suite = TestSuite(
                project_id=project.id,
                analysis_id=analysis.id if analysis else None,
                name="Multi-Layer Unit Test Suite",
                description="Contract and smoke invariant checks synthesized from AST signatures and annotations.",
                total_cases=exec_result.total_tests,
                version="1.0.0",
                is_immutable=True,
                generated_test_sha256=generated_file_sha if not reuse_existing else None,
            )
            db.add(suite)
            await db.flush()
        else:
            suite.total_cases = exec_result.total_tests
            if not reuse_existing and generated_file_sha:
                suite.generated_test_sha256 = generated_file_sha

        run_status = TestRunStatus.COMPLETED if exec_result.exit_code == 0 else TestRunStatus.FAILED
        test_run = TestRun(
            project_id=project.id,
            suite_id=suite.id,
            status=run_status,
            total_tests=exec_result.total_tests,
            passed_tests=exec_result.passed_tests,
            failed_tests=exec_result.failed_tests,
            error_tests=exec_result.skipped_tests,
            duration_ms=exec_result.duration_ms,
            target_environment={"type": "SANDBOX_UNIT", "framework": "pytest", "isolation": "0_EGRESS"},
            triggered_by=current_user.id,
            completed_at=utc_now(),
        )
        db.add(test_run)
        await db.flush()

        for idx, t in enumerate(exec_result.test_outcomes):
            nodeid = t.get("nodeid") or f"test_unit_{idx}"
            fn_label = nodeid.split("::")[-1]
            test_origin = detect_unit_test_origin(
                str(repo_dir),
                nodeid,
                generated_sha256=generated_file_sha,
                preexisting_user_paths=preexisting_user_paths,
            )
            test_case = TestCase(
                suite_id=suite.id,
                name=fn_label,
                test_type=TestType.HAPPY_PATH,
                execution_order=idx + 1,
                specification={"nodeid": nodeid, "duration": t.get("duration", 0.0), "test_origin": test_origin},
                depends_on=[],
            )
            db.add(test_case)
            await db.flush()

            outcome = TestOutcome.PASS if t.get("outcome") == "passed" else TestOutcome.FAIL
            result_rec = TestResult(
                test_run_id=test_run.id,
                test_case_id=test_case.id,
                endpoint=fn_label,
                method="UNIT",
                test_type=TestType.HAPPY_PATH,
                outcome=outcome,
                status_code=0 if outcome == TestOutcome.PASS else 1,
                request_data={"nodeid": nodeid},
                response_data={"outcome": t.get("outcome")},
                execution_time_ms=round(t.get("duration", 0.0) * 1000, 2),
                assertion_failures=[t.get("crash_message")] if t.get("crash_message") else [],
                error_message=t.get("crash_message"),
            )
            db.add(result_rec)

        await db.flush()
        if exec_result.failed_tests > 0 or exec_result.exit_code != 0:
            from app.services.analysis_service import FailureAnalysisService
            fa_service = FailureAnalysisService(db)
            await fa_service.analyze_run_failures(project.id, test_run.id)

        await db.commit()
    except Exception as e:
        import logging
        logging.getLogger("astra").warning(f"Could not persist unit test run to DB: {e}")


async def run_project_unit_tests(
    db: AsyncSession, project_id: uuid.UUID, current_user: User
) -> dict:
    from engine.analyzer.function_extractor import FunctionExtractor
    from engine.execution.unit_test_executor import UnitTestExecutor
    from engine.execution.sandbox_client import SandboxRequestError, SandboxUnavailableError

    project = await get_project_by_id(db, project_id, current_user)
    repo_dir = _resolve_or_clone_unit_test_repo(project)

    contracts = FunctionExtractor.extract_from_directory(repo_dir)
    if not contracts:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No callable functions discovered in this repository for unit testing.",
        )

    analysis = await get_latest_project_analysis(db, project_id, current_user)
    (
        gen_test_file,
        synth_skipped_count,
        synth_skipped_reasons,
        reuse_existing,
        generated_file_sha,
        preexisting_user_paths,
    ) = await _prepare_unit_test_suite(db, project, analysis, repo_dir, contracts)

    try:
        exec_result = UnitTestExecutor.run_prepared_tests(
            repo_dir,
            gen_test_file,
            synth_skipped_count=synth_skipped_count,
            synth_skipped_reasons=synth_skipped_reasons,
        )
        if not reuse_existing:
            _commit_generated_unit_tests(repo_dir)
    except (SandboxUnavailableError, SandboxRequestError) as exc:
        await _record_unit_test_sandbox_failure(db, project, analysis, current_user, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE if isinstance(exc, SandboxUnavailableError) else status.HTTP_502_BAD_GATEWAY,
            detail=f"Sandbox runner unavailable: {exc}",
        ) from exc

    await _persist_unit_test_execution(
        db,
        project,
        analysis,
        current_user,
        repo_dir,
        exec_result,
        reuse_existing,
        generated_file_sha,
        preexisting_user_paths,
    )

    return {
        "total_tests": exec_result.total_tests,
        "passed_tests": exec_result.passed_tests,
        "failed_tests": exec_result.failed_tests,
        "skipped_tests": exec_result.skipped_tests,
        "duration_ms": exec_result.duration_ms,
        "pass_rate": exec_result.pass_rate,
        "line_coverage_percent": exec_result.line_coverage_percent,
        "generation_scope": getattr(exec_result, "generation_scope", "contract_smoke"),
        "skipped_generation_count": exec_result.skipped_generation_count,
        "skipped_generation_reasons": exec_result.skipped_generation_reasons,
        "using_edited_test_file": bool(reuse_existing),
        "test_outcomes": exec_result.test_outcomes,
        "raw_stdout": exec_result.raw_stdout,
        "exit_code": exec_result.exit_code,
    }


async def reset_generated_unit_tests(
    db: AsyncSession, project_id: uuid.UUID, current_user: User
) -> dict:
    """Delete synthesized tests/generated/astra/test_unit_astra.py and clear stored hash."""
    from app.models.domain import TestSuite

    project = await get_project_by_id(db, project_id, current_user)
    candidates = [
        SCRATCH_BASE_DIR / str(project.id),
        Path(f"/app/workspaces/{project.id}/repository"),
    ]
    deleted_file = False
    for cand in candidates:
        if not cand.exists() or cand.is_symlink():
            continue
        root_res = cand.resolve()
        gen_file = (root_res / "tests" / "generated" / "astra" / "test_unit_astra.py").resolve(strict=False)
        if gen_file.is_relative_to(root_res) and gen_file.is_file() and not gen_file.is_symlink():
            gen_file.unlink()
            deleted_file = True

    suites = (
        await db.execute(
            select(TestSuite).where(
                TestSuite.project_id == project.id,
                TestSuite.generated_test_sha256.isnot(None),
            )
        )
    ).scalars().all()
    for s in suites:
        s.generated_test_sha256 = None
    await db.commit()

    return {
        "status": "RESET",
        "deleted_file": deleted_file,
        "cleared_suites": len(suites),
    }
