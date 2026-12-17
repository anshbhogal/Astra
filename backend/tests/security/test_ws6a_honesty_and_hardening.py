"""WS6a Security, Honesty, ML Hardening & Docs Gating Tests."""

import json
import uuid
from pathlib import Path

import pandas as pd
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token, get_password_hash
from app.models.canonical import G2Defect, G2RepairCandidate, G2RepairJob, G2RepairVerification
from app.models.domain import (
    DiscoveredEndpoint,
    LanguageFramework,
    Project,
    ProjectAnalysis,
    ProjectMember,
    TestCase,
    TestOutcome,
    TestResult,
    TestRun,
    TestRunStatus,
    TestSuite,
    TestType,
    User,
    UserRole,
)
from app.services.ml_service import MLService
from ml.prioritization.prioritizer import XGBoostTestPrioritizer


# ---------------------------------------------------------------------------
# WS6a (C): ML path traversal, version validation, SHA-256 sidecar & churn drop
# ---------------------------------------------------------------------------

def test_ws6a_ml_model_uuid_version_and_sha256_sidecar(tmp_path):
    rows = [
        {
            "sample_id": f"s_{i}",
            "project_id": str(uuid.uuid4()),
            "test_case_id": f"tc_{i % 4}",
            "test_run_id": f"run_{i}",
            "historical_failure_rate_prev": (i % 4) / 4.0,
            "recent_failure_rate_5runs": (i % 4) / 4.0,
            "transition_entropy_prev": 0.25,
            "avg_latency_prev_ms": 100.0 + i,
            "latency_std_prev_ms": 5.0,
            "category_severity_weight": 0.8,
            "target_failed": 1 if (i % 4) >= 2 else 0,
        }
        for i in range(16)
    ]
    prioritizer = XGBoostTestPrioritizer(model_dir=str(tmp_path))
    prioritizer.train(pd.DataFrame(rows))

    # Drop dead constant code_churn_score from runtime FEATURE_COLUMNS
    from ml.prioritization import prioritizer as prio_mod
    assert "code_churn_score" not in prio_mod.FEATURE_COLUMNS

    # Reject non-UUID project_id & traversal / invalid version strings
    valid_pid = str(uuid.uuid4())
    for bad_pid in ("proj_1", "../escape", "not-a-uuid", f"{valid_pid}/../x"):
        with pytest.raises(ValueError):
            prioritizer.save_model(bad_pid, version="v1.0")
        with pytest.raises(ValueError):
            prioritizer.load_model(bad_pid, version="v1.0")

    for bad_ver in ("../evil", "v1/../../x", "v1;rm", "a" * 33, ""):
        with pytest.raises(ValueError):
            prioritizer.save_model(valid_pid, version=bad_ver)
        with pytest.raises(ValueError):
            prioritizer.load_model(valid_pid, version=bad_ver)

    # Save writes SHA-256 sidecar and load_model verifies it
    saved_path = Path(prioritizer.save_model(valid_pid, version="v1.0"))
    sidecar = Path(str(saved_path) + ".sha256")
    assert sidecar.is_file(), "Expected .sha256 sidecar next to saved joblib model"

    fresh = XGBoostTestPrioritizer(model_dir=str(tmp_path))
    assert fresh.load_model(valid_pid, version="v1.0") is True

    # Tampering with either model bytes or missing sidecar must fail verification
    saved_path.write_bytes(saved_path.read_bytes() + b"TAMPERED")
    tampered = XGBoostTestPrioritizer(model_dir=str(tmp_path))
    assert tampered.load_model(valid_pid, version="v1.0") is False


def test_ws6a_benchmark_evaluation_results_declares_simulated_provenance():
    base = Path(__file__).resolve().parents[2]
    eval_path = base / "ml" / "benchmark_data" / "v2_validated" / "evaluation_results.json"
    if not eval_path.exists():
        eval_path = Path(__file__).resolve().parents[3] / "ml" / "benchmark_data" / "v2_validated" / "evaluation_results.json"
    data = json.loads(eval_path.read_text(encoding="utf-8"))
    assert data.get("provenance") == "SIMULATED"


@pytest.mark.asyncio
async def test_ws6a_flakiness_batched_queries_and_ml_api_honesty_fields(
    client: AsyncClient,
    db_session: AsyncSession,
    tmp_path,
    monkeypatch,
):
    user = User(
        email=f"ml_ws6a_{uuid.uuid4().hex[:6]}@astra.local",
        full_name="ML Dev",
        hashed_password=get_password_hash("Pass123!"),
        role=UserRole.DEVELOPER,
        is_active=True,
        is_approved=True,
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    proj = Project(
        name="WS6a ML Honesty",
        repository_url="https://github.com/org/ws6a-ml",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=user.id,
    )
    db_session.add(proj)
    await db_session.commit()
    await db_session.refresh(proj)
    db_session.add(ProjectMember(project_id=proj.id, user_id=user.id, role=UserRole.DEVELOPER))

    suite = TestSuite(project_id=proj.id, name="Suite", total_cases=15, version="1.0")
    db_session.add(suite)
    await db_session.flush()

    tcs = []
    for idx in range(15):
        tc = TestCase(suite_id=suite.id, name=f"test_case_{idx}", test_type=TestType.HAPPY_PATH, execution_order=idx, specification={"endpoint": f"/ep/{idx}"})
        db_session.add(tc)
        tcs.append(tc)
    await db_session.flush()

    run = TestRun(project_id=proj.id, suite_id=suite.id, status=TestRunStatus.COMPLETED, total_tests=15, passed_tests=10, failed_tests=5)
    db_session.add(run)
    await db_session.flush()

    for idx, tc in enumerate(tcs):
        db_session.add(TestResult(
            test_run_id=run.id,
            test_case_id=tc.id,
            endpoint=f"/ep/{idx}",
            method="GET",
            test_type=TestType.HAPPY_PATH,
            outcome=TestOutcome.FAIL if idx % 3 == 0 else TestOutcome.PASS,
            execution_time_ms=50.0 + idx,
        ))
    await db_session.commit()

    # Check batched query count during evaluate_project_flakiness (must be bounded constant <= 4 SELECTs for 15 test cases)
    select_count = 0

    def _count_sql(conn, cursor, statement, parameters, context, executemany):
        nonlocal select_count
        if statement.lstrip().upper().startswith("SELECT"):
            select_count += 1

    sync_engine = db_session.bind.sync_engine if hasattr(db_session.bind, "sync_engine") else db_session.bind
    event.listen(sync_engine, "before_cursor_execute", _count_sql)
    try:
        svc = MLService(db_session)
        recs = await svc.evaluate_project_flakiness(proj.id)
        assert len(recs) == 15
    finally:
        event.remove(sync_engine, "before_cursor_execute", _count_sql)
    assert select_count <= 4, f"Expected batched flakiness queries (<=4 SELECTs), got {select_count} (N+1 regression)"

    # Prioritization API exposes model_type, is_trained, training_data_nature even in cold start
    headers = {"Authorization": f"Bearer {create_access_token(subject=user.id)}"}
    r_cold = await client.get(f"/api/v1/projects/{proj.id}/ml/prioritize", headers=headers)
    assert r_cold.status_code == 200, r_cold.text
    cold_body = r_cold.json()
    assert cold_body.get("is_trained") is False
    assert "heuristic" in (cold_body.get("model_type") or "").lower()
    assert cold_body.get("training_data_nature") in ("NONE", "HEURISTIC_COLD_START")


# ---------------------------------------------------------------------------
# WS6a (D) & (B): Gate /docs /redoc /openapi.json + HTTPS Secure cookie
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ws6a_docs_gated_outside_development_and_cookie_secure_on_https(
    client: AsyncClient,
    db_session: AsyncSession,
):
    from app import main as main_mod

    assert hasattr(main_mod, "create_app"), "app.main must define create_app(environment=...)"
    prod_app = main_mod.create_app(environment="production")
    async with AsyncClient(transport=ASGITransport(app=prod_app), base_url="http://test") as pc:
        for doc_path in ("/docs", "/redoc", "/api/v1/openapi.json"):
            r = await pc.get(doc_path)
            assert r.status_code == 404, f"{doc_path} must be 404 in production, got {r.status_code}"

    dev_app = main_mod.create_app(environment="development")
    async with AsyncClient(transport=ASGITransport(app=dev_app), base_url="http://test") as dc:
        assert (await dc.get("/docs")).status_code == 200
        assert (await dc.get("/api/v1/openapi.json")).status_code == 200

    # Refresh cookie must carry Secure when request arrives over HTTPS (X-Forwarded-Proto: https)
    u = User(
        email=f"https_ws6a_{uuid.uuid4().hex[:6]}@astra.local",
        full_name="HTTPS User",
        hashed_password=get_password_hash("StrongPass123!"),
        role=UserRole.DEVELOPER,
        is_active=True,
        is_approved=True,
    )
    db_session.add(u)
    await db_session.commit()
    login_r = await client.post(
        "/api/v1/auth/login",
        json={"email": u.email, "password": "StrongPass123!"},
        headers={"X-Forwarded-Proto": "https"},
    )
    assert login_r.status_code == 200
    set_cookie = login_r.headers.get("set-cookie", "")
    assert "httponly" in set_cookie.lower()
    assert "; secure" in set_cookie.lower(), f"Expected Secure cookie on HTTPS request, got: {set_cookie}"


# ---------------------------------------------------------------------------
# WS6a (A-backend): Repair verification honesty & Analyzer stats/endpoints
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ws6a_repair_candidates_and_analyzer_graph_surface_real_metadata(
    client: AsyncClient,
    db_session: AsyncSession,
):
    dev = User(
        email=f"apr_ws6a_{uuid.uuid4().hex[:6]}@astra.local",
        full_name="APR User",
        hashed_password=get_password_hash("StrongPass123!"),
        role=UserRole.DEVELOPER,
        is_active=True,
        is_approved=True,
    )
    db_session.add(dev)
    await db_session.commit()
    await db_session.refresh(dev)

    proj = Project(
        name="WS6a Surfacing",
        repository_url="https://github.com/org/ws6a-surf",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=dev.id,
    )
    db_session.add(proj)
    await db_session.commit()
    await db_session.refresh(proj)
    db_session.add(ProjectMember(project_id=proj.id, user_id=dev.id, role=UserRole.DEVELOPER))

    analysis = ProjectAnalysis(
        project_id=proj.id,
        repository_url=proj.repository_url,
        branch="main",
        knowledge_graph={
            "graph_schema_version": "2.0",
            "nodes": [{"id": "mod:app/a.py", "label": "app/a.py", "type": "MODULE", "properties": {}}],
            "edges": [],
            "stats": {"ambiguous_calls": 3, "scan_stats": {"truncated_by_max_files": True, "skipped_size": 1, "skipped_symlink": 0}},
        },
    )
    db_session.add(analysis)
    await db_session.flush()
    db_session.add(DiscoveredEndpoint(
        analysis_id=analysis.id,
        method="GET",
        path="/ambiguous",
        function_name="ambiguous_fn",
        parameters=[],
        framework="PYTHON_FASTAPI",
        confidence=0.6,
        file_path="app/a.py",
        line_number=10,
    ))

    defect = G2Defect(
        project_id=proj.id,
        defect_key="DEF-WS6A-1",
        title="Sample defect",
        description="Sample defect description",
        severity="MAJOR",
        priority="P2",
        status="NEW",
        source="AUTOMATED_ANALYSIS",
        defect_test_origin="GENERATED",
    )
    db_session.add(defect)
    await db_session.flush()

    job = G2RepairJob(
        defect_id=defect.id,
        project_id=proj.id,
        source_commit_sha="0" * 40,
        engine_version="2.0",
        config_hash="c" * 64,
        request_hash="r" * 64,
        status="FAILED",
    )
    db_session.add(job)
    await db_session.flush()

    cand = G2RepairCandidate(
        repair_job_id=job.id,
        defect_id=defect.id,
        candidate_rank=1,
        generation_method="DETERMINISTIC",
        mutator_type="NULL_SAFETY_GUARD_MUTATOR",
        base_commit_sha="0" * 40,
        target_file="app/a.py",
        target_ast_hash="a" * 64,
        target_node_type="FunctionDef",
        patch_diff="--- a/app/a.py\n+++ b/app/a.py\n",
        patch_sha256="p" * 64,
        candidate_hash="h" * 64,
        syntax_valid=True,
        policy_valid=False,
        ranking_score=0.0,
        status="REJECTED",
    )
    db_session.add(cand)
    await db_session.commit()

    headers = {"Authorization": f"Bearer {create_access_token(subject=dev.id)}"}
    r_cand = await client.get(f"/api/v1/repair/defects/{defect.id}/candidates", headers=headers)
    assert r_cand.status_code == 200
    c_item = r_cand.json()[0]
    assert c_item.get("defect_test_origin") == "GENERATED"
    assert c_item.get("verified") is False
    assert c_item.get("defect_test_passed") is None
    assert c_item.get("sanity_result") is False
    assert c_item.get("regressions_count") is None

    r_graph = await client.get(f"/api/v1/projects/{proj.id}/graph", headers=headers)
    assert r_graph.status_code == 200
    g_data = r_graph.json()
    assert g_data.get("graph_schema_version") == "2.0"
    assert g_data.get("stats", {}).get("ambiguous_calls") == 3
    assert g_data.get("stats", {}).get("scan_stats", {}).get("truncated_by_max_files") is True

    r_eps = await client.get(f"/api/v1/projects/{proj.id}/endpoints", headers=headers)
    assert r_eps.status_code == 200
    ep_item = r_eps.json()["items"][0]
    assert ep_item.get("prefix_unresolved") is True
