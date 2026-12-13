import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import jwt
import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, settings
from app.core.security import create_access_token, get_password_hash
from app.api.v1.code_editor import safe_resolve
from app.models.canonical import G2Defect, G2RepairCandidate, G2RepairJob
from app.models.domain import (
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
    RequirementSpecModel,
    TestCase,
    TestOutcome,
    TestResult,
    TestRun,
    TestSuite,
    User,
    UserRole,
)


async def _make_user(db: AsyncSession, role: UserRole, prefix: str):
    u = User(
        email=f"{prefix}_{uuid.uuid4().hex[:6]}@astra.local",
        hashed_password=get_password_hash("AuditPass123!"),
        full_name=prefix,
        role=role,
        is_active=True,
        is_approved=True,
    )
    db.add(u)
    await db.flush()
    tok = create_access_token(subject=u.id, token_version=u.token_version)
    return u, {"Authorization": f"Bearer {tok}"}


@pytest.mark.asyncio
async def test_1_5_cross_tenant_child_idor_all_methods(client: AsyncClient, db_session: AsyncSession):
    # Create User A (Admin/Owner) with Project A and full hierarchy of child resources
    user_a, headers_a = await _make_user(db_session, UserRole.DEVELOPER, "userA")
    user_b, headers_b = await _make_user(db_session, UserRole.DEVELOPER, "userB")

    proj_a = Project(
        name="Tenant A App",
        repository_url="https://github.com/org/app-a",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=user_a.id,
    )
    proj_b = Project(
        name="Tenant B App",
        repository_url="https://github.com/org/app-b",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=user_b.id,
    )
    db_session.add_all([proj_a, proj_b])
    await db_session.flush()

    analysis_a = ProjectAnalysis(
        project_id=proj_a.id,
        repository_url=proj_a.repository_url,
        branch="main",
        status="COMPLETED",
    )
    suite_a = TestSuite(project_id=proj_a.id, name="Suite A", total_cases=1)
    db_session.add_all([analysis_a, suite_a])
    await db_session.flush()

    tc_a = TestCase(
        suite_id=suite_a.id, name="TC A", test_type="HAPPY_PATH",
        specification={"method": "GET", "path": "/secret-a"},
        execution_order=1,
    )
    run_a = TestRun(project_id=proj_a.id, suite_id=suite_a.id, total_tests=1, triggered_by=user_a.id)
    gen_job_a = GenerationJob(
        project_id=proj_a.id, analysis_id=analysis_a.id, status=GenerationJobStatus.PENDING,
        configuration={}, configuration_hash="h", seed=1,
    )
    reg_a = RegressionAnalysisModel(
        project_id=proj_a.id,
        analysis_fingerprint="fpRegA",
        base_commit="aaa",
        target_commit="bbb",
    )
    db_session.add_all([tc_a, run_a, gen_job_a, reg_a])
    await db_session.flush()

    res_a = TestResult(
        test_run_id=run_a.id, test_case_id=tc_a.id, endpoint="/secret-a", method="GET",
        outcome=TestOutcome.FAIL, status_code=500,
    )
    db_session.add(res_a)
    await db_session.flush()

    fa_a = FailureAnalysisModel(
        project_id=proj_a.id, run_id=run_a.id, test_result_id=str(res_a.id),
        test_case_id=str(tc_a.id),
        category="APPLICATION_BUG", summary="Secret A bug",
        error_message="ZeroDivisionError", failing_file="a.py", failing_line=10,
        failing_function="fn_a", fingerprint="fpA", status="OPEN",
    )
    defect_a = G2Defect(
        id=fa_a.id, project_id=proj_a.id, defect_key="DEF-A1", title="Defect A",
        description="Secret", severity="MAJOR", priority="P2", status="NEW",
        fingerprint="fpA", source="AUTOMATED_ANALYSIS",
    )
    db_session.add_all([fa_a, defect_a])
    await db_session.flush()

    heal_a = HealingCandidateModel(
        project_id=proj_a.id, test_case_id=tc_a.id, failure_analysis_id=fa_a.id,
        source_run_id=run_a.id, original_specification={"orig": True},
        proposed_specification={"hijacked": True}, patch_operations=[], confidence=0.9,
        status=HealingCandidateStatus.PENDING,
    )
    rjob_a = G2RepairJob(
        defect_id=defect_a.id, project_id=proj_a.id, status="COMPLETED",
        trigger_type="MANUAL", engine_version="2.0",
        source_commit_sha="aaa111", config_hash="cfg1", request_hash="req1",
    )
    db_session.add_all([heal_a, rjob_a])
    await db_session.flush()

    rcand_a = G2RepairCandidate(
        repair_job_id=rjob_a.id, defect_id=defect_a.id, candidate_rank=1,
        generation_method="MUTATOR", mutator_type="GUARD", target_file="a.py",
        patch_diff="--- a\n+++ b\n", candidate_hash="chash1", patch_scope="SCOPE_1",
        ranking_score=0.9, status="VERIFIED",
        base_commit_sha="aaa111", target_ast_hash="asth1", target_node_type="FunctionDef", patch_sha256="psha1",
    )
    report_a = QualityReportModel(
        project_id=proj_a.id, title="Confidential Report A", quality_score=99.0,
        summary_metrics={}, html_content="<h1>Secret A</h1>", sha256_hash="h",
    )
    db_session.add_all([rcand_a, report_a])
    await db_session.commit()

    # User B attacks User A's child IDs (and via User B's own project_id where nested)
    checks = [
        ("GET", f"/api/v1/test-runs/{run_a.id}"),
        ("GET", f"/api/v1/test-runs/{run_a.id}/results"),
        ("POST", f"/api/v1/test-runs/{run_a.id}/cancel"),
        ("GET", f"/api/v1/test-suites/{suite_a.id}/cases"),
        ("GET", f"/api/v1/generation-jobs/{gen_job_a.id}"),
        ("POST", f"/api/v1/generation-jobs/{gen_job_a.id}/cancel"),
        ("GET", f"/api/v1/regression/analyses/{reg_a.id}"),
        ("GET", f"/api/v1/analytics/reports/{report_a.id}/export"),
        ("GET", f"/api/v1/repair/jobs/{rjob_a.id}"),
        ("GET", f"/api/v1/repair/defects/{defect_a.id}/candidates"),
        ("POST", f"/api/v1/repair/defects/{defect_a.id}/trigger"),
        ("POST", f"/api/v1/repair/candidates/{rcand_a.id}/authorize-pr"),
        ("POST", f"/api/v1/projects/{proj_b.id}/defects/{fa_a.id}/comments", {"message": "pwn", "status_change": "FIXED"}),
        ("PATCH", f"/api/v1/projects/{proj_b.id}/defects/{fa_a.id}/status", {"status": "FIXED"}),
        ("POST", f"/api/v1/projects/{proj_b.id}/ml/healing-candidates/{heal_a.id}/apply"),
    ]

    breaches = []
    for item in checks:
        method, url = item[0], item[1]
        body = item[2] if len(item) > 2 else None
        resp = await client.request(method, url, headers=headers_b, json=body)
        print(f"RECORD IDOR {method:5} {url:68} -> {resp.status_code}")
        if resp.status_code not in (403, 404):
            breaches.append((method, url, resp.status_code, resp.text[:120]))

    assert not breaches, f"FINDING: Cross-tenant breaches: {breaches}"


@pytest.mark.asyncio
async def test_1_5_viewer_mutations_on_assigned_project(client: AsyncClient, db_session: AsyncSession):
    owner, _ = await _make_user(db_session, UserRole.DEVELOPER, "owner")
    viewer, headers_v = await _make_user(db_session, UserRole.VIEWER, "viewer")
    proj = Project(
        name="Viewer Target", repository_url="https://github.com/org/v",
        default_branch="main", language_framework=LanguageFramework.PYTHON_FASTAPI, owner_id=owner.id,
    )
    db_session.add(proj)
    await db_session.flush()
    db_session.add(ProjectMember(project_id=proj.id, user_id=viewer.id, role=UserRole.VIEWER))
    await db_session.commit()

    viewer_muts = [
        ("POST", f"/api/v1/projects/{proj.id}/requirements/upload", {"filename": "a.md", "source_type": "MARKDOWN", "content": "# Req\nMust work"}),
        ("POST", f"/api/v1/analytics/projects/{proj.id}/reports", {"title": "Viewer Created"}),
        ("POST", f"/api/v1/projects/{proj.id}/regression/analyze", {"base_commit": "HEAD~1", "target_commit": "HEAD", "diff_text": ""}),
        ("POST", f"/api/v1/projects/{proj.id}/ml/train", None),
        ("POST", f"/api/v1/benchmarks/run", {"mode": "MODE_A_RULES", "repetitions": 1}),
    ]
    allowed_for_viewer = []
    for method, url, payload in viewer_muts:
        resp = await client.request(method, url, headers=headers_v, json=payload)
        print(f"RECORD VIEWER {method} {url} -> {resp.status_code}")
        if resp.status_code < 400:
            allowed_for_viewer.append((method, url, resp.status_code))
    assert not allowed_for_viewer, f"FINDING: VIEWER role allowed to mutate: {allowed_for_viewer}"


@pytest.mark.asyncio
async def test_1_5_jwt_and_redis_revocation_edge_cases(client: AsyncClient, db_session: AsyncSession):
    u, _ = await _make_user(db_session, UserRole.DEVELOPER, "jwtu")
    await db_session.commit()

    # 1. alg=none forged token
    none_tok = jwt.encode({"sub": str(u.id), "type": "access", "exp": datetime.now(timezone.utc) + timedelta(minutes=5)}, "", algorithm="none")
    r_none = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {none_tok}"})
    print("RECORD JWT alg=none:", r_none.status_code)
    assert r_none.status_code == 401

    # 2. expired token
    exp_tok = create_access_token(subject=u.id, expires_delta=timedelta(seconds=-10))
    r_exp = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {exp_tok}"})
    print("RECORD JWT expired:", r_exp.status_code)
    assert r_exp.status_code == 401

    # 3. logout & get_current_user when Redis is None (fail-open check)
    valid_tok = create_access_token(subject=u.id)
    with patch("app.core.security.get_redis_client", return_value=None):
        r_out = await client.post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {valid_tok}"})
        r_me = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {valid_tok}"})
        r_ref = await client.post("/api/v1/auth/refresh", json={"refresh_token": "any"})
    print("RECORD Redis-down logout/me/refresh:", r_out.status_code, r_me.status_code, r_ref.status_code)
    assert r_me.status_code == 401, "FINDING: Logged-out/revoked token check fails open when Redis is unavailable"


@pytest.mark.asyncio
async def test_1_5_webhook_replay_when_delivery_header_omitted(client: AsyncClient, db_session: AsyncSession):
    u, _ = await _make_user(db_session, UserRole.ADMIN, "wh")
    proj = Project(
        name="WH Proj", repository_url="https://github.com/org/wh-repo",
        default_branch="main", language_framework=LanguageFramework.PYTHON_FASTAPI, owner_id=u.id,
    )
    db_session.add(proj)
    await db_session.commit()

    body = json.dumps({"repository": {"full_name": "org/wh-repo", "clone_url": "https://github.com/org/wh-repo"}, "sender": {"login": "octo"}}).encode()
    sig = "sha256=" + hmac.new(settings.GITHUB_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()

    r1 = await client.post("/api/v1/webhooks/github", content=body, headers={"X-Hub-Signature-256": sig, "X-GitHub-Event": "push"})
    r2 = await client.post("/api/v1/webhooks/github", content=body, headers={"X-Hub-Signature-256": sig, "X-GitHub-Event": "push"})
    print("RECORD Webhook missing X-GitHub-Delivery replay:", r1.status_code, r1.json().get("status"), r2.status_code, r2.json().get("status"))
    assert r2.json().get("status") == "DUPLICATE_IGNORED", "FINDING: Omitting X-GitHub-Delivery bypasses webhook replay protection"


@pytest.mark.asyncio
async def test_1_5_cors_500_origin_reflection_and_prod_secrets():
    # Prod defaults check
    prod = Settings(ENVIRONMENT="production")
    print("RECORD prod defaults accepted JWT[:4]=", prod.JWT_SECRET[:4], "WEBHOOK[:4]=", prod.GITHUB_WEBHOOK_SECRET[:4])

    # 500 error reflection handler PoC directly
    from app.main import unhandled_exception_handler
    from starlette.requests import Request
    scope = {
        "type": "http", "method": "GET", "path": "/boom",
        "headers": [(b"origin", b"https://evil.example")],
    }
    req = Request(scope)
    resp = await unhandled_exception_handler(req, RuntimeError("postgresql://user:s3cr3t@postgres:5432/db failed"))
    print("RECORD 500 handler headers:", dict(resp.headers), "body:", resp.body.decode())
    assert resp.headers.get("access-control-allow-origin") != "https://evil.example", "FINDING: 500 handler reflects arbitrary Origin with credentials + leaks str(exc)"


def test_1_6_code_editor_path_and_git_checks(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".git" / "hooks").mkdir(parents=True)
    # 1. Can safe_resolve write into .git/hooks/post-checkout?
    hook = safe_resolve(ws, ".git/hooks/post-checkout")
    print("RECORD 1.6 safe_resolve(.git/hooks/post-checkout):", hook)
    # 2. Traversal / %2e%2e / leading slash
    try:
        trav = safe_resolve(ws, "../outside.txt")
        print("RECORD 1.6 ../outside.txt:", trav)
    except HTTPException as exc:
        print("RECORD 1.6 ../outside.txt blocked:", exc.status_code, exc.detail)
    slash_path = safe_resolve(ws, "/etc/passwd")
    print("RECORD 1.6 /etc/passwd mapped inside ws:", slash_path)
    pct_path = safe_resolve(ws, "%2e%2e/outside.txt")
    print("RECORD 1.6 %2e%2e/outside.txt:", pct_path)
    assert ".git" not in str(hook), "FINDING: safe_resolve permits reading/overwriting .git/hooks and .git/config in Code Studio"
