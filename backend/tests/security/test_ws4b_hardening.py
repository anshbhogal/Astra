"""WS4b failing-first & permanent hardening tests (items 1, 4 backend, 5, 7)."""

import ast
import hashlib
import hmac
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, _DEV_FALLBACK_FERNET_KEY, settings
from app.core.rate_limit import limiter
from app.core.security import create_access_token
from app.models.canonical import G2Defect
from app.models.domain import (
    FailureAnalysisModel,
    LanguageFramework,
    Project,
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
from app.services.analysis_service import FailureAnalysisService


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


@pytest.mark.asyncio
async def test_test_run_api_rejects_local_sandbox_and_allowed_networks_and_forces_external(
    client: AsyncClient,
    admin_user: User,
    admin_headers: dict,
    db_session: AsyncSession,
):
    """WS4b (1): User API cannot set environment_type=LOCAL_SANDBOX or allowed_networks; stored run uses EXTERNAL + server allowed_networks."""
    proj = Project(
        id=uuid.uuid4(),
        name=f"TR Policy {uuid.uuid4().hex[:6]}",
        repository_url="https://github.com/astra/target-policy.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=admin_user.id,
    )
    suite = TestSuite(
        id=uuid.uuid4(),
        project_id=proj.id,
        name="API Suite",
        total_cases=1,
        version="1.0.0",
    )
    db_session.add_all([proj, suite])
    await db_session.commit()

    # 1. Attempting LOCAL_SANDBOX rejected with 422
    r_local = await client.post(
        f"/api/v1/projects/{proj.id}/test-runs",
        json={
            "suite_id": str(suite.id),
            "target_base_url": "http://127.0.0.1:8000",
            "environment_type": "LOCAL_SANDBOX",
        },
        headers=admin_headers,
    )
    assert r_local.status_code == 422, f"Expected 422 for LOCAL_SANDBOX, got {r_local.status_code} {r_local.text}"

    # 2. Attempting allowed_networks rejected with 422
    r_nets = await client.post(
        f"/api/v1/projects/{proj.id}/test-runs",
        json={
            "suite_id": str(suite.id),
            "target_base_url": "https://api.example.com",
            "allowed_networks": ["127.0.0.1", "169.254.169.254"],
        },
        headers=admin_headers,
    )
    assert r_nets.status_code == 422, f"Expected 422 for allowed_networks, got {r_nets.status_code} {r_nets.text}"

    # 3. Valid request (target URL only) succeeds with server-enforced EXTERNAL, allowed_networks=[], verify_ssl=True
    with patch("app.tasks.execution_tasks.run_test_suite_execution_task.delay") as mock_delay:
        mock_delay.return_value = type("T", (), {"id": f"task-{uuid.uuid4().hex[:8]}"})()
        r_ok = await client.post(
            f"/api/v1/projects/{proj.id}/test-runs",
            json={
                "suite_id": str(suite.id),
                "target_base_url": "https://api.example.com",
            },
            headers=admin_headers,
        )
    assert r_ok.status_code == 202, r_ok.text
    run_id = uuid.UUID(r_ok.json()["id"])
    stored = (await db_session.execute(select(TestRun).where(TestRun.id == run_id))).scalar_one()
    assert stored.target_environment["environment_type"] == "EXTERNAL"
    assert stored.target_environment["allowed_networks"] == []
    assert stored.target_environment["verify_ssl"] is True


def test_code_editor_has_no_repo_git_or_index_commit_bypassing_safe_git():
    """WS4b (4 backend): code_editor.py must route git mutating commands through _run_safe_git, never repo.git.* or repo.index.commit."""
    code_path = Path(__file__).resolve().parents[2] / "app" / "api" / "v1" / "code_editor.py"
    src = code_path.read_text(encoding="utf-8")
    tree = ast.parse(src)

    forbidden_calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Attribute):
            # e.g., repo.git.add or repo.index.commit
            if node.value.attr == "git":
                forbidden_calls.append(f"line {node.lineno}: .git.{node.attr}")
            if node.value.attr == "index" and node.attr == "commit":
                forbidden_calls.append(f"line {node.lineno}: .index.commit")
    assert not forbidden_calls, f"code_editor.py still bypasses _run_safe_git: {forbidden_calls}"


@pytest.mark.asyncio
async def test_webhooks_malformed_id_returns_401_body_cap_413_rate_limit_and_project_bool(
    client: AsyncClient,
    admin_headers: dict,
    admin_user: User,
    db_session: AsyncSession,
):
    """WS4b (5): malformed project_id -> 401, >5MB body -> 413 before HMAC, per-IP rate limit -> 429, webhook_secret_configured bool."""
    # 1. Malformed project_id must return exact same 401 as unknown project (not 422)
    payload = b'{"repository":{"full_name":"acme/app"}}'
    for url in (
        "/api/v1/webhooks/github/not-a-uuid",
        "/api/v1/repair/webhooks/github/not-a-uuid/pr-merged",
    ):
        r = await client.post(
            url,
            content=payload,
            headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": "d1", "X-Hub-Signature-256": "sha256=" + "0" * 64},
        )
        assert r.status_code == 401, f"{url} returned {r.status_code} ({r.text}) instead of 401"
        assert r.json().get("detail") == "Invalid webhook signature."

    # 2. >5 MB raw body rejected with 413 BEFORE HMAC
    oversize_body = b"x" * (5 * 1024 * 1024 + 16)
    fake_id = str(uuid.uuid4())
    with patch("app.core.webhook_crypto.verify_project_webhook_request", side_effect=AssertionError("HMAC must not run on >5MB body")):
        r_big1 = await client.post(
            f"/api/v1/webhooks/github/{fake_id}",
            content=oversize_body,
            headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": "d2"},
        )
        assert r_big1.status_code == 413, f"Expected 413 on webhooks >5MB, got {r_big1.status_code} {r_big1.text}"

        r_big2 = await client.post(
            f"/api/v1/repair/webhooks/github/{fake_id}/pr-merged",
            content=oversize_body,
            headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "d3"},
        )
        assert r_big2.status_code == 413, f"Expected 413 on repair webhook >5MB, got {r_big2.status_code} {r_big2.text}"

    # 3. ProjectResponse includes webhook_secret_configured boolean (True when encrypted present, False when NULL)
    c_resp = await client.post(
        "/api/v1/projects/",
        json={
            "name": f"BoolProj {uuid.uuid4().hex[:6]}",
            "repository_url": "https://github.com/acme/boolproj.git",
            "default_branch": "main",
            "language_framework": "PYTHON_FASTAPI",
        },
        headers=admin_headers,
    )
    assert c_resp.status_code == 201, c_resp.text
    proj_id = uuid.UUID(c_resp.json()["id"])
    assert c_resp.json().get("webhook_secret_configured") is True

    g_resp = await client.get(f"/api/v1/projects/{proj_id}", headers=admin_headers)
    assert g_resp.status_code == 200
    assert g_resp.json().get("webhook_secret_configured") is True

    # Null legacy secret -> webhook_secret_configured is False
    proj_row = (await db_session.execute(select(Project).where(Project.id == proj_id))).scalar_one()
    proj_row.webhook_secret_encrypted = None
    await db_session.commit()
    g_null = await client.get(f"/api/v1/projects/{proj_id}", headers=admin_headers)
    assert g_null.status_code == 200
    assert g_null.json().get("webhook_secret_configured") is False

    # 4. Per-IP rate limit on both project webhook routes even when an Authorization header is sent
    prev_enabled = limiter.enabled
    limiter.enabled = True
    try:
        limiter._storage.reset()
        tok = create_access_token(subject=admin_user.id, token_version=admin_user.token_version)
        hdrs = {
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": "d-rl",
            "X-Hub-Signature-256": "sha256=" + "0" * 64,
            "Authorization": f"Bearer {tok}",
        }
        statuses_1 = []
        for _ in range(62):
            resp = await client.post(f"/api/v1/webhooks/github/{fake_id}", content=payload, headers=hdrs)
            statuses_1.append(resp.status_code)
            if resp.status_code == 429:
                break
        assert 429 in statuses_1, f"Expected 429 rate-limit on /webhooks/github/{{id}}, got {set(statuses_1)}"

        limiter._storage.reset()
        statuses_2 = []
        for _ in range(62):
            resp = await client.post(f"/api/v1/repair/webhooks/github/{fake_id}/pr-merged", content=payload, headers=hdrs)
            statuses_2.append(resp.status_code)
            if resp.status_code == 429:
                break
        assert 429 in statuses_2, f"Expected 429 rate-limit on /repair/webhooks/github/{{id}}/pr-merged, got {set(statuses_2)}"
    finally:
        limiter._storage.reset()
        limiter.enabled = prev_enabled


def test_webhook_encryption_key_dev_warning_and_prod_rejection():
    """WS4b (5): Startup warning flags default/unset WEBHOOK_ENCRYPTION_KEY and production validator rejects it."""
    dev_unset = Settings(
        ENVIRONMENT="development",
        JWT_SECRET="a_strong_nondefault_jwt_secret_value_32chars",
        GEMINI_API_KEY="k",
        GITHUB_WEBHOOK_SECRET="a_strong_nondefault_webhook_secret_value_32chars",
        SANDBOX_SERVICE_TOKEN="a_strong_nondefault_sandbox_token_value_32chars",
        WEBHOOK_ENCRYPTION_KEY="",
    )
    warns = dev_unset.get_startup_security_warnings()
    assert any("WEBHOOK_ENCRYPTION_KEY" in w for w in warns), warns

    for bad_key in ("", _DEV_FALLBACK_FERNET_KEY):
        with pytest.raises(Exception, match="WEBHOOK_ENCRYPTION_KEY"):
            Settings(
                ENVIRONMENT="production",
                JWT_SECRET="a_strong_nondefault_jwt_secret_value_32chars",
                GITHUB_WEBHOOK_SECRET="a_strong_nondefault_webhook_secret_value_32chars",
                SANDBOX_SERVICE_TOKEN="a_strong_nondefault_sandbox_token_value_32chars",
                DATABASE_URL="postgresql+asyncpg://astra:strong_prod_pw_9988@postgres:5432/astra",
                WEBHOOK_ENCRYPTION_KEY=bad_key,
            )


@pytest.mark.asyncio
async def test_defect_test_origin_persisted_and_exposed_in_api(
    client: AsyncClient,
    admin_user: User,
    admin_headers: dict,
    db_session: AsyncSession,
):
    """WS4b (7): defect_test_origin (GENERATED vs USER) persisted on FailureAnalysisModel & G2Defect and exposed in API."""
    proj = Project(
        id=uuid.uuid4(),
        name=f"OriginProj {uuid.uuid4().hex[:6]}",
        repository_url="https://github.com/acme/origin.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=admin_user.id,
    )
    suite = TestSuite(
        id=uuid.uuid4(),
        project_id=proj.id,
        name="Multi-Layer Unit Test Suite",
        total_cases=2,
        version="1.0.0",
    )
    run = TestRun(
        id=uuid.uuid4(),
        project_id=proj.id,
        suite_id=suite.id,
        status=TestRunStatus.FAILED,
        total_tests=2,
        passed_tests=0,
        failed_tests=2,
        error_tests=0,
        duration_ms=10.0,
        triggered_by=admin_user.id,
    )
    tc_gen = TestCase(
        id=uuid.uuid4(),
        suite_id=suite.id,
        name="test_generated_zero_div",
        test_type=TestType.HAPPY_PATH,
        execution_order=1,
        specification={"nodeid": "tests/generated/astra/test_unit_astra.py::test_generated_zero_div"},
        depends_on=[],
    )
    tc_user = TestCase(
        id=uuid.uuid4(),
        suite_id=suite.id,
        name="test_user_logic",
        test_type=TestType.HAPPY_PATH,
        execution_order=2,
        specification={"nodeid": "tests/test_calculator.py::test_user_logic"},
        depends_on=[],
    )
    tr_gen = TestResult(
        id=uuid.uuid4(),
        test_run_id=run.id,
        test_case_id=tc_gen.id,
        endpoint="test_generated_zero_div",
        method="UNIT",
        test_type=TestType.HAPPY_PATH,
        outcome=TestOutcome.FAIL,
        status_code=1,
        request_data={"nodeid": "tests/generated/astra/test_unit_astra.py::test_generated_zero_div"},
        execution_time_ms=5.0,
        error_message="ZeroDivisionError: division by zero",
    )
    tr_user = TestResult(
        id=uuid.uuid4(),
        test_run_id=run.id,
        test_case_id=tc_user.id,
        endpoint="test_user_logic",
        method="UNIT",
        test_type=TestType.HAPPY_PATH,
        outcome=TestOutcome.FAIL,
        status_code=1,
        request_data={"nodeid": "tests/test_calculator.py::test_user_logic"},
        execution_time_ms=5.0,
        error_message="AssertionError: expected 4 got 5",
    )
    db_session.add_all([proj, suite, run, tc_gen, tc_user, tr_gen, tr_user])
    await db_session.commit()

    svc = FailureAnalysisService(db_session)
    analyses = await svc.analyze_run_failures(proj.id, run.id)
    assert len(analyses) == 2

    by_tc = {a.test_case_id: a for a in analyses}
    assert by_tc[str(tc_gen.id)].defect_test_origin == "GENERATED"
    assert by_tc[str(tc_user.id)].defect_test_origin == "USER"

    g2_gen = (await db_session.execute(select(G2Defect).where(G2Defect.id == by_tc[str(tc_gen.id)].id))).scalar_one()
    g2_user = (await db_session.execute(select(G2Defect).where(G2Defect.id == by_tc[str(tc_user.id)].id))).scalar_one()
    assert g2_gen.defect_test_origin == "GENERATED"
    assert g2_user.defect_test_origin == "USER"

    # API exposure on failure-analysis, defect detail, and editor defects endpoints
    r_fa = await client.get(f"/api/v1/projects/{proj.id}/runs/{run.id}/failure-analysis", headers=admin_headers)
    assert r_fa.status_code == 200
    origins_fa = {item["test_case_id"]: item.get("defect_test_origin") for item in r_fa.json()}
    assert origins_fa[str(tc_gen.id)] == "GENERATED"
    assert origins_fa[str(tc_user.id)] == "USER"

    r_detail = await client.get(f"/api/v1/projects/{proj.id}/defects/{g2_gen.id}", headers=admin_headers)
    assert r_detail.status_code == 200
    assert r_detail.json().get("defect_test_origin") == "GENERATED"
