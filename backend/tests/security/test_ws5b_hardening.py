"""WS5b Security & Integrity Hardening Tests (Failed-Sig Limiter, DB Test-Origin SHA-256, Mock Port Caps)."""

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
from app.core.security import create_access_token, get_password_hash
from app.core.webhook_crypto import (
    _FAILED_SIG_BUCKETS,
    _FAILED_SIG_IP_BUCKETS,
    encrypt_webhook_secret,
)
from app.models.canonical import G2Defect
from app.models.domain import FailureAnalysisModel, LanguageFramework, Project, ProjectMember, TestSuite, User, UserRole
from app.services.analyzer_service import detect_unit_test_origin
from app.services.sandbox_server_service import SandboxServerService


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# WS5b (1): Per-(IP, project_id) 20/min + global IP 200/min + LRU 10k cap
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ws5b_failed_sig_isolated_per_project_and_lru_bounded(
    client: AsyncClient,
    db_session: AsyncSession,
    admin_user: User,
):
    sec_a = "sec_ws5b_alpha_" + uuid.uuid4().hex
    sec_b = "sec_ws5b_beta_" + uuid.uuid4().hex
    proj_a = Project(
        name="WS5b Proj A",
        repository_url="https://github.com/org/ws5b-a",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=admin_user.id,
        webhook_secret_encrypted=encrypt_webhook_secret(sec_a),
    )
    proj_b = Project(
        name="WS5b Proj B",
        repository_url="https://github.com/org/ws5b-b",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=admin_user.id,
        webhook_secret_encrypted=encrypt_webhook_secret(sec_b),
    )
    db_session.add_all([proj_a, proj_b])
    await db_session.commit()
    pid_a, pid_b = str(proj_a.id), str(proj_b.id)

    body_a = json.dumps({"repository": {"html_url": "https://github.com/org/ws5b-a"}}).encode()
    body_b = json.dumps({"repository": {"html_url": "https://github.com/org/ws5b-b"}}).encode()

    _FAILED_SIG_BUCKETS.clear()
    prev_enabled = limiter.enabled
    limiter.enabled = True
    try:
        limiter._storage.reset()
        # 30 failed attempts against Project A trigger 429 on Project A after 20 failures
        statuses_a = []
        for idx in range(30):
            r = await client.post(
                f"/api/v1/webhooks/github/{pid_a}",
                content=body_a,
                headers={
                    "X-GitHub-Event": "push",
                    "X-GitHub-Delivery": f"ws5b-bad-a-{idx}",
                    "X-Hub-Signature-256": "sha256=" + "0" * 64,
                },
            )
            statuses_a.append(r.status_code)
        assert statuses_a[:20] == [401] * 20, f"First 20 failures should return 401, got {statuses_a[:22]}"
        assert 429 in statuses_a[20:], f"21st+ failure on project A should trigger 429, got {statuses_a[20:]}"

        # Project B MUST remain completely unaffected for the same client IP
        with patch("app.tasks.cicd_tasks.process_github_webhook_task.delay") as mock_task:
            mock_task.return_value = type("T", (), {"id": "t-b"})()
            r_b = await client.post(
                f"/api/v1/webhooks/github/{pid_b}",
                content=body_b,
                headers={
                    "X-GitHub-Event": "push",
                    "X-GitHub-Delivery": f"ws5b-ok-b-{uuid.uuid4().hex}",
                    "X-Hub-Signature-256": _sign(body_b, sec_b),
                },
            )
        assert r_b.status_code == 202, f"Project B should not be throttled by Project A failures: {r_b.text}"

        # Per-IP global ceiling at 200/min across distinct projects + LRU eviction cap at 10,000
        from app.core.webhook_crypto import (
            _FAILED_SIG_BUCKET_MAX_ENTRIES,
            _FAILED_SIG_MAX_PER_IP,
            _FAILED_SIG_MAX_PER_KEY,
            _enforce_failed_sig_limit,
        )
        assert _FAILED_SIG_MAX_PER_KEY == 20
        assert _FAILED_SIG_MAX_PER_IP == 200
        assert _FAILED_SIG_BUCKET_MAX_ENTRIES == 10_000

        # Global IP limit blocks at 200 even across unique projects
        _FAILED_SIG_BUCKETS.clear()
        _FAILED_SIG_IP_BUCKETS.clear()
        for i in range(200):
            _enforce_failed_sig_limit("198.51.100.77", str(uuid.UUID(int=i + 1)), increment=True)
        with pytest.raises(Exception) as exc_201:
            _enforce_failed_sig_limit("198.51.100.77", str(uuid.UUID(int=201)), increment=True)
        assert getattr(exc_201.value, "status_code", None) == 429

        # Populate >10k keys and verify LRU eviction keeps size <= 10_000
        _FAILED_SIG_BUCKETS.clear()
        _FAILED_SIG_IP_BUCKETS.clear()
        for i in range(10_050):
            _enforce_failed_sig_limit(f"10.0.{(i // 256) % 256}.{i % 256}", str(uuid.UUID(int=i + 1)), increment=True)
        assert len(_FAILED_SIG_BUCKETS) <= 10_000
        assert len(_FAILED_SIG_IP_BUCKETS) <= 10_000
    finally:
        _FAILED_SIG_BUCKETS.clear()
        _FAILED_SIG_IP_BUCKETS.clear()
        limiter._storage.reset()
        limiter.enabled = prev_enabled


# ---------------------------------------------------------------------------
# WS5b (2): DB-stored generated_test_sha256 + Code Studio edit -> USER
# ---------------------------------------------------------------------------

def test_ws5b_detect_origin_requires_db_hash_match_not_git_author(tmp_path):
    """Even if committed under astra@local, missing or mismatched stored hash MUST return USER."""
    repo = tmp_path / "git_spoof"
    (repo / "tests" / "generated" / "astra").mkdir(parents=True)
    tf = repo / "tests" / "generated" / "astra" / "test_unit_astra.py"
    content = "def test_fake():\n    assert False\n"
    tf.write_text(content, encoding="utf-8")

    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "ASTRA Unit"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "astra@local"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "spoofed author"], cwd=repo, check=True, capture_output=True)

    # No stored hash -> USER (cannot fall back to git author)
    assert detect_unit_test_origin(str(repo), "tests/generated/astra/test_unit_astra.py::test_fake") == "USER"
    # Mismatched hash -> USER
    assert detect_unit_test_origin(
        str(repo),
        "tests/generated/astra/test_unit_astra.py::test_fake",
        generated_sha256="deadbeef" * 8,
    ) == "USER"
    # Matching DB hash -> GENERATED (even without git)
    real_sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    assert detect_unit_test_origin(
        str(repo),
        "tests/generated/astra/test_unit_astra.py::test_fake",
        generated_sha256=real_sha,
    ) == "GENERATED"


@pytest.mark.asyncio
async def test_ws5b_code_studio_edit_generated_test_rerun_becomes_user(
    client: AsyncClient,
    db_session: AsyncSession,
    tmp_path,
    monkeypatch,
):
    dev = User(
        email=f"dev_ws5b_{uuid.uuid4().hex[:6]}@astra.local",
        full_name="Dev User",
        hashed_password=get_password_hash("DevPass123!"),
        role=UserRole.DEVELOPER,
        is_active=True,
        is_approved=True,
    )
    tester = User(
        email=f"tester_ws5b_{uuid.uuid4().hex[:6]}@astra.local",
        full_name="Tester User",
        hashed_password=get_password_hash("TestPass123!"),
        role=UserRole.TESTER,
        is_active=True,
        is_approved=True,
    )
    db_session.add_all([dev, tester])
    await db_session.commit()
    await db_session.refresh(dev)
    await db_session.refresh(tester)

    project = Project(
        name="WS5b CodeStudio Edit Test",
        repository_url="https://github.com/org/ws5b-codestudio",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=dev.id,
        default_branch="main",
    )
    db_session.add(project)
    await db_session.commit()
    await db_session.refresh(project)
    db_session.add_all([
        ProjectMember(project_id=project.id, user_id=dev.id, role=UserRole.DEVELOPER),
        ProjectMember(project_id=project.id, user_id=tester.id, role=UserRole.TESTER),
    ])
    await db_session.commit()

    import shutil
    from pathlib import Path as _Path

    scratch_root = _Path("/app/scratch") if _Path("/app/scratch").is_dir() else tmp_path
    repo_dir = scratch_root / str(project.id)
    (repo_dir / "app").mkdir(parents=True, exist_ok=True)
    try:
        (repo_dir / "app" / "__init__.py").write_text("", encoding="utf-8")
        (repo_dir / "app" / "calc.py").write_text(
            "def divide_by(x: int) -> float:\n    return 10 / x\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Init"], cwd=repo_dir, check=True)
        subprocess.run(["git", "config", "user.email", "init@example.com"], cwd=repo_dir, check=True)
        subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)

        import app.services.analyzer_service as analyzer_svc
        import app.api.v1.code_editor as code_editor_api

        monkeypatch.setattr(code_editor_api, "ensure_workspace", lambda proj: repo_dir)
        monkeypatch.setattr(analyzer_svc, "SCRATCH_BASE_DIR", scratch_root)

        dev_headers = {"Authorization": f"Bearer {create_access_token(subject=dev.id)}"}
        tester_headers = {"Authorization": f"Bearer {create_access_token(subject=tester.id)}"}

        # Check if TestSuite stores generated_test_sha256
        assert hasattr(TestSuite, "generated_test_sha256"), "TestSuite must define generated_test_sha256 column"

        r1 = await client.post(f"/api/v1/projects/{project.id}/unit-tests/run", headers=tester_headers)
        assert r1.status_code == 200, r1.text
        suite_row = (
            await db_session.execute(
                select(TestSuite).where(TestSuite.project_id == project.id, TestSuite.name == "Multi-Layer Unit Test Suite")
            )
        ).scalar_one()
        gen_file = repo_dir / "tests" / "generated" / "astra" / "test_unit_astra.py"
        assert gen_file.is_file()
        expected_sha = hashlib.sha256(gen_file.read_bytes()).hexdigest()
        assert suite_row.generated_test_sha256 == expected_sha

        # Defect from boundary divide_by(0) should be GENERATED initially
        fa1 = (await db_session.execute(select(FailureAnalysisModel).where(FailureAnalysisModel.project_id == project.id))).scalars().all()
        assert fa1 and all(f.defect_test_origin == "GENERATED" for f in fa1)

        # Developer edits generated test file via Code Studio PUT /code/file
        edited_test = (
            "import sys\nfrom pathlib import Path\n"
            "REPO_ROOT = Path('/workspace')\n"
            "if str(REPO_ROOT) not in sys.path:\n    sys.path.insert(0, str(REPO_ROOT))\n"
            "from app.calc import divide_by\n\n"
            "def test_edited_by_user_fails():\n"
            "    assert divide_by(2) == 999\n"
        )
        put_res = await client.put(
            f"/api/v1/projects/{project.id}/code/file",
            json={"path": "tests/generated/astra/test_unit_astra.py", "content": edited_test},
            headers=dev_headers,
        )
        assert put_res.status_code == 200, put_res.text

        # Re-run unit tests -> must run user's edited test without overwriting it and classify defect as USER
        r2 = await client.post(f"/api/v1/projects/{project.id}/unit-tests/run", headers=tester_headers)
        assert r2.status_code == 200, r2.text
        assert gen_file.read_text(encoding="utf-8") == edited_test

        g2_rows = (await db_session.execute(select(G2Defect).where(G2Defect.project_id == project.id))).scalars().all()
        edited_defects = [d for d in g2_rows if "test_edited_by_user_fails" in (d.title or "") or d.defect_test_origin == "USER"]
        assert edited_defects, f"Expected USER defect after Code Studio edit, got {[(d.title, d.defect_test_origin) for d in g2_rows]}"
        assert all(d.defect_test_origin == "USER" for d in edited_defects)
    finally:
        shutil.rmtree(repo_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# WS5b (3): Mock-server port range 20000-29999 + compose port rejection
# ---------------------------------------------------------------------------

def test_ws5b_mock_port_range_and_compose_exclusions():
    suggested = SandboxServerService.get_suggested_port()
    assert 20000 <= suggested <= 29999, f"Suggested port {suggested} outside 20000-29999"

    for bad_port in (5432, 5433, 6379, 8000, 8001, 3000, 2375, 8123, 19999, 30000):
        with pytest.raises(Exception):
            SandboxServerService._validate_port(bad_port)
