"""WS4c failing-first & permanent backend security tests: use_sandbox_server, webhook rate limits/HMAC/project dedupe, and user-committed test origin."""

import hashlib
import hmac
import json
import subprocess
import uuid
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limit import limiter
from app.models.canonical import G2Defect
from app.models.domain import (
    FailureAnalysisModel,
    LanguageFramework,
    Project,
    TestCase,
    TestOutcome,
    TestResult,
    TestRun,
    TestRunStatus,
    TestSuite,
    TestType,
    User,
    WebhookEventModel,
)
from app.services.analysis_service import FailureAnalysisService
from app.services.sandbox_server_service import SandboxServerService
from engine.security.ssrf_protector import SSRFProtector, SSRFValidationError


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


@pytest.mark.asyncio
async def test_use_sandbox_server_rejects_user_host_limits_port_and_works_with_mock_server(
    client: AsyncClient,
    admin_user: User,
    admin_headers: dict,
    db_session: AsyncSession,
):
    """WS4c (1): use_sandbox_server rejects user-supplied target_base_url, rejects wrong ports, and locks allowlist to live mock host:port."""
    proj = Project(
        id=uuid.uuid4(),
        name=f"SandboxPolicy {uuid.uuid4().hex[:6]}",
        repository_url="https://github.com/astra/sb-policy.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=admin_user.id,
    )
    suite = TestSuite(
        id=uuid.uuid4(),
        project_id=proj.id,
        name="Sandbox Suite",
        total_cases=1,
        version="1.0.0",
    )
    db_session.add_all([proj, suite])
    await db_session.commit()

    # 1. User supplying target_base_url alongside use_sandbox_server=True must be rejected (422)
    r_named = await client.post(
        f"/api/v1/projects/{proj.id}/test-runs",
        json={
            "suite_id": str(suite.id),
            "use_sandbox_server": True,
            "target_base_url": "http://host.docker.internal:5433",
        },
        headers=admin_headers,
    )
    assert r_named.status_code == 422, f"Expected 422 when naming host with use_sandbox_server=True, got {r_named.status_code}"

    # 2. Server reads live mock server from SandboxServerService, locks allowlist to exact host:port
    mock_status = {
        "project_id": str(proj.id),
        "status": "RUNNING",
        "port": 8765,
        "base_url": "http://127.0.0.1:8765",
        "internal_url": "http://host.docker.internal:8765",
    }
    with (
        patch.object(SandboxServerService, "get_server_status", return_value=mock_status),
        patch("app.tasks.execution_tasks.run_test_suite_execution_task.delay") as mock_delay,
    ):
        mock_delay.return_value = type("T", (), {"id": f"task-{uuid.uuid4().hex[:8]}"})()
        r_ok = await client.post(
            f"/api/v1/projects/{proj.id}/test-runs",
            json={"suite_id": str(suite.id), "use_sandbox_server": True},
            headers=admin_headers,
        )
    assert r_ok.status_code == 202, r_ok.text
    run_id = uuid.UUID(r_ok.json()["id"])
    stored = (await db_session.execute(select(TestRun).where(TestRun.id == run_id))).scalar_one()
    te = stored.target_environment
    assert te["environment_type"] == "LOCAL_SANDBOX"
    assert te["allowed_networks"] == ["host.docker.internal:8765"]
    assert te["base_url"] == "http://host.docker.internal:8765"

    # 3. Verify SSRFProtector accepts exact mock host:port and rejects Postgres/Redis/wrong ports on same host
    from engine.models.target_env import TargetEnvironmentConfig

    cfg = TargetEnvironmentConfig.from_dict(te)
    ok, _ = SSRFProtector.validate_url("http://host.docker.internal:8765/health", cfg)
    assert ok is True
    for bad_port in (5433, 6379, 8000, 8766):
        with pytest.raises(SSRFValidationError):
            SSRFProtector.validate_url(f"http://host.docker.internal:{bad_port}/", cfg)


@pytest.mark.asyncio
async def test_webhook_project_scoped_dedupe_fallback_hmac_and_rate_limits(
    client: AsyncClient,
    admin_headers: dict,
    dev_headers: dict,
    db_session: AsyncSession,
):
    """WS4c (5): (IP, project_id) rate limit 600/min, strict per-IP failed-sig limit, always compute fallback HMAC, and project-scoped body_sha256 dedupe."""
    c_a = await client.post(
        "/api/v1/projects/",
        json={
            "name": f"WH Scope A {uuid.uuid4().hex[:6]}",
            "repository_url": "https://github.com/acme/shared-repo.git",
            "default_branch": "main",
            "language_framework": "PYTHON_FASTAPI",
        },
        headers=admin_headers,
    )
    c_b = await client.post(
        "/api/v1/projects/",
        json={
            "name": f"WH Scope B {uuid.uuid4().hex[:6]}",
            "repository_url": "https://github.com/acme/shared-repo.git",
            "default_branch": "main",
            "language_framework": "PYTHON_FASTAPI",
        },
        headers=dev_headers,
    )
    assert c_a.status_code == 201 and c_b.status_code == 201
    pid_a, sec_a = c_a.json()["id"], c_a.json()["webhook_secret"]
    pid_b, sec_b = c_b.json()["id"], c_b.json()["webhook_secret"]

    # 1. Identical body in Project A and Project B must BOTH be PROCESSED (project-scoped body_sha256 dedupe)
    identical_body = json.dumps({
        "ref": "refs/heads/main",
        "repository": {"full_name": "acme/shared-repo", "clone_url": "https://github.com/acme/shared-repo.git"},
        "nonce": uuid.uuid4().hex,
    }).encode("utf-8")

    with patch("app.tasks.cicd_tasks.process_github_webhook_task.delay") as mock_task:
        mock_task.return_value = type("T", (), {"id": "t-1"})()
        r1 = await client.post(
            f"/api/v1/webhooks/github/{pid_a}",
            content=identical_body,
            headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": f"d-{uuid.uuid4().hex}", "X-Hub-Signature-256": _sign(identical_body, sec_a)},
        )
        r2 = await client.post(
            f"/api/v1/webhooks/github/{pid_b}",
            content=identical_body,
            headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": f"d-{uuid.uuid4().hex}", "X-Hub-Signature-256": _sign(identical_body, sec_b)},
        )
    assert r1.status_code == 202 and r1.json()["status"] == "ACCEPTED", r1.text
    assert r2.status_code == 202 and r2.json()["status"] == "ACCEPTED", f"Project B identical body was falsely deduped: {r2.text}"

    # Replay inside Project A still blocked
    r1_dup = await client.post(
        f"/api/v1/webhooks/github/{pid_a}",
        content=identical_body,
        headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": f"d-{uuid.uuid4().hex}", "X-Hub-Signature-256": _sign(identical_body, sec_a)},
    )
    assert r1_dup.status_code == 202 and r1_dup.json()["status"] == "DUPLICATE_IGNORED"

    # 2. Fallback HMAC must ALWAYS be invoked even when project has NULL webhook_secret_encrypted
    row_a = (await db_session.execute(select(Project).where(Project.id == uuid.UUID(pid_a)))).scalar_one()
    row_a.webhook_secret_encrypted = None
    await db_session.commit()
    with patch("engine.cicd.hmac_validator.HMACValidator.verify_github_signature", return_value=False) as mock_hmac:
        r_null = await client.post(
            f"/api/v1/webhooks/github/{pid_a}",
            content=identical_body,
            headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": f"d-{uuid.uuid4().hex}", "X-Hub-Signature-256": "sha256=" + "0" * 64},
        )
        assert r_null.status_code == 401
        assert mock_hmac.call_count == 1, "Fallback HMAC check must run even when secret is NULL"

    # 3. Strict per-(IP, project_id) (20/min) & per-IP (200/min) failed-signature rate limit triggers 429 well before 600/min valid limit
    from app.core.webhook_crypto import _FAILED_SIG_BUCKETS, _FAILED_SIG_IP_BUCKETS

    _FAILED_SIG_BUCKETS.clear()
    _FAILED_SIG_IP_BUCKETS.clear()
    prev_enabled = limiter.enabled
    limiter.enabled = True
    try:
        limiter._storage.reset()
        bad_statuses = []
        for idx in range(25):
            resp = await client.post(
                f"/api/v1/webhooks/github/{pid_b}",
                content=identical_body,
                headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": f"bad-{idx}", "X-Hub-Signature-256": "sha256=" + "f" * 64},
            )
            bad_statuses.append(resp.status_code)
            if resp.status_code == 429:
                break
        assert 429 in bad_statuses, f"Expected strict per-IP failed-signature 429, got {bad_statuses}"
    finally:
        _FAILED_SIG_BUCKETS.clear()
        _FAILED_SIG_IP_BUCKETS.clear()
        limiter._storage.reset()
        limiter.enabled = prev_enabled


@pytest.mark.asyncio
async def test_user_committed_file_under_generated_path_labeled_user(
    tmp_path,
    admin_user: User,
    db_session: AsyncSession,
):
    """WS4c (7): A user-committed test file placed at tests/generated/astra/test_unit_astra.py is classified USER, not GENERATED."""
    repo = tmp_path / "user_spoof_repo"
    (repo / "tests" / "generated" / "astra").mkdir(parents=True)
    user_test = repo / "tests" / "generated" / "astra" / "test_unit_astra.py"
    user_test.write_text("def test_user_handwritten():\n    assert False\n", encoding="utf-8")

    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "External Dev"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "user committed file under generated path"], cwd=repo, check=True, capture_output=True)

    from app.services.analyzer_service import detect_unit_test_origin

    origin = detect_unit_test_origin(str(repo), "tests/generated/astra/test_unit_astra.py::test_user_handwritten", generated_sha256="astra_fresh_hash")
    assert origin == "USER"
