"""WS6b-0 Security Hardening & Honesty Verification Tests."""

import hashlib
import hmac
import json
import uuid
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.security import create_access_token, get_password_hash
from app.core.webhook_crypto import (
    _FAILED_SIG_BUCKETS,
    _FAILED_SIG_IP_BUCKETS,
    encrypt_webhook_secret,
)
from app.models.domain import (
    LanguageFramework,
    MLModelArtifactModel,
    Project,
    ProjectMember,
    TestSuite,
    User,
    UserRole,
)
from app.services.ml_service import MLService
from engine.cicd.hmac_validator import HMACValidator
from ml.prioritization.prioritizer import XGBoostTestPrioritizer


# ---------------------------------------------------------------------------
# WS6b-0 (1): MODEL_SIGNING_KEY + HMAC-SHA256 ML Model Integrity
# ---------------------------------------------------------------------------

def test_ws6b0_model_signing_key_production_and_hmac_rejects_plain_sha(tmp_path):
    # Production validator must reject missing/default MODEL_SIGNING_KEY
    fernet_key = Fernet.generate_key().decode("ascii")
    with pytest.raises(Exception, match="MODEL_SIGNING_KEY"):
        Settings(
            ENVIRONMENT="production",
            JWT_SECRET="prod_jwt_secret_key_that_is_over_32_characters_long_abc",
            GITHUB_WEBHOOK_SECRET="prod_webhook_secret_override_64chars_value_1234567890",
            SANDBOX_SERVICE_TOKEN="prod_sandbox_token_override_1234567890_abcdef",
            WEBHOOK_ENCRYPTION_KEY=fernet_key,
            DATABASE_URL="postgresql+asyncpg://astra_user:strong_prod_pw_999@postgres:5432/astra_db",
            MODEL_SIGNING_KEY=None,
        )

    dev_settings = Settings(ENVIRONMENT="development", MODEL_SIGNING_KEY=None)
    warnings_list = dev_settings.get_startup_security_warnings()
    assert any("MODEL_SIGNING_KEY" in w for w in warnings_list)

    # Train & save model; tampering bytes + recomputing plain SHA-256 must fail load_model()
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
    pid = str(uuid.uuid4())
    model_path = Path(prioritizer.save_model(pid, version="v1.0"))

    # Overwrite model payload and replace any sidecar with an unsigned plain SHA-256 digest
    model_path.write_bytes(b"TAMPERED_PICKLE_PAYLOAD")
    tampered_sha = hashlib.sha256(b"TAMPERED_PICKLE_PAYLOAD").hexdigest()
    Path(f"{model_path}.sha256").write_text(tampered_sha, encoding="ascii")
    Path(f"{model_path}.hmac").write_text(tampered_sha, encoding="ascii")

    reloaded = XGBoostTestPrioritizer(model_dir=str(tmp_path))
    assert reloaded.load_model(pid, version="v1.0") is False


# ---------------------------------------------------------------------------
# WS6b-0 (2): Self-hosted CSP (no cdn.jsdelivr.net, object-src 'none')
# ---------------------------------------------------------------------------

def test_ws6b0_nginx_csp_self_hosted_monaco():
    csp = ""
    try:
        import httpx as _httpx
        resp = _httpx.get("http://frontend:3000/", timeout=3.0)
        csp = resp.headers.get("content-security-policy", "")
    except Exception:
        nginx_conf = Path(__file__).resolve().parents[3] / "frontend" / "nginx.conf"
        csp = nginx_conf.read_text(encoding="utf-8")
    assert csp, "Missing CSP header / nginx.conf"
    assert "cdn.jsdelivr.net" not in csp
    assert "object-src 'none'" in csp


# ---------------------------------------------------------------------------
# WS6b-0 (4): Cookie Attributes & Origin CSRF Protection on /refresh & /logout
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ws6b0_refresh_and_logout_origin_csrf_and_cookie_attrs(
    client: AsyncClient, db_session: AsyncSession
):
    uid = uuid.uuid4()
    user = User(
        id=uid,
        email=f"csrf_{uid.hex[:8]}@example.com",
        hashed_password=get_password_hash("StrongPassword!123"),
        full_name="CSRF Test User",
        role=UserRole.DEVELOPER,
        is_active=True,
        is_approved=True,
    )
    db_session.add(user)
    await db_session.commit()

    login_res = await client.post(
        "/api/v1/auth/login",
        json={"email": user.email, "password": "StrongPassword!123"},
        headers={"X-Forwarded-Proto": "https"},
    )
    assert login_res.status_code == 200
    set_cookie = login_res.headers.get("set-cookie", "")
    low_cookie = set_cookie.lower()
    assert "httponly" in low_cookie
    assert "samesite=lax" in low_cookie
    assert "path=/api/v1/auth" in low_cookie
    assert "secure" in low_cookie

    access_tok = login_res.json()["access_token"]

    for bad_origin in ("https://evil.example", "http://attacker.local", "null", ""):
        r_ref = await client.post(
            "/api/v1/auth/refresh",
            headers={"Origin": bad_origin},
            json={"refresh_token": "dummy"},
        )
        assert r_ref.status_code == 403, f"/refresh accepted Origin={bad_origin!r}: {r_ref.status_code}"

        r_out = await client.post(
            "/api/v1/auth/logout",
            headers={"Origin": bad_origin, "Authorization": f"Bearer {access_tok}"},
        )
        assert r_out.status_code == 403, f"/logout accepted Origin={bad_origin!r}: {r_out.status_code}"

    # Allowed origin succeeds
    r_ok = await client.post(
        "/api/v1/auth/logout",
        headers={"Origin": "http://localhost:3000", "Authorization": f"Bearer {access_tok}"},
    )
    assert r_ok.status_code == 200


# ---------------------------------------------------------------------------
# WS6b-0 (5): Webhook Limiter Canonical Key & Redis INCR+EXPIRE + Isolation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ws6b0_webhook_canonical_key_redis_counter_and_isolation(
    client: AsyncClient, db_session: AsyncSession
):
    from app.core.rate_limit import limiter
    from app.core.webhook_crypto import canonicalize_webhook_project_key, enforce_failed_sig_limit

    raw_uid = str(uuid.uuid4()).upper()
    assert canonicalize_webhook_project_key(f"  {raw_uid}  ") == raw_uid.lower()
    assert canonicalize_webhook_project_key("../../evil/" + ("a" * 300)) == "invalid"
    assert len(canonicalize_webhook_project_key("../../evil/" + ("a" * 300))) <= 36

    # Fake Redis recording INCR + EXPIRE calls
    class _FakeRedis:
        def __init__(self):
            self.counts = {}
            self.ttls = {}

        async def incr(self, key: str) -> int:
            self.counts[key] = self.counts.get(key, 0) + 1
            return self.counts[key]

        async def expire(self, key: str, ttl: int) -> bool:
            self.ttls[key] = ttl
            return True

        async def get(self, key: str):
            val = self.counts.get(key)
            return str(val) if val is not None else None

    fake_redis = _FakeRedis()
    prev_enabled = limiter.enabled
    limiter.enabled = True
    try:
        uid = uuid.uuid4()
        user = User(
            id=uid,
            email=f"wh_{uid.hex[:8]}@example.com",
            hashed_password=get_password_hash("StrongPassword!123"),
            full_name="WH User",
            role=UserRole.ADMIN,
            is_active=True,
        )
        sec_a = "secret_project_a_1234567890"
        sec_b = "secret_project_b_1234567890"
        proj_a = Project(
            id=uuid.uuid4(),
            name="WH Proj A",
            repository_url="https://github.com/acme/repo-a.git",
            default_branch="main",
            language_framework=LanguageFramework.PYTHON_FASTAPI,
            owner_id=uid,
            webhook_secret_encrypted=encrypt_webhook_secret(sec_a),
        )
        proj_b = Project(
            id=uuid.uuid4(),
            name="WH Proj B",
            repository_url="https://github.com/acme/repo-b.git",
            default_branch="main",
            language_framework=LanguageFramework.PYTHON_FASTAPI,
            owner_id=uid,
            webhook_secret_encrypted=encrypt_webhook_secret(sec_b),
        )
        db_session.add_all([user, proj_a, proj_b])
        await db_session.commit()

        async def _get_fake_redis():
            return fake_redis

        with patch("app.core.security.get_redis_client", side_effect=_get_fake_redis):
            # Trigger 30 failed signatures on Project A
            body_a = json.dumps({"repository": {"clone_url": "https://github.com/acme/repo-a.git"}}).encode()
            for i in range(25):
                r_fail = await client.post(
                    f"/api/v1/webhooks/github/{proj_a.id}",
                    content=body_a,
                    headers={
                        "X-Hub-Signature-256": "sha256=" + ("0" * 64),
                        "X-GitHub-Event": "push",
                        "X-GitHub-Delivery": f"del-fail-{i}",
                        "Content-Type": "application/json",
                    },
                )
                if i < 20:
                    assert r_fail.status_code == 401
                else:
                    assert r_fail.status_code == 429

            assert any(k.startswith("webhook:failed_sig:") for k in fake_redis.counts)
            assert all(ttl == 60 for ttl in fake_redis.ttls.values())

            # Project B still accepts valid identical payload body!
            shared_body = json.dumps({
                "ref": "refs/heads/main",
                "repository": {"full_name": "acme/repo-b"},
            }).encode()
            sig_b = "sha256=" + hmac.new(sec_b.encode(), shared_body, hashlib.sha256).hexdigest()
            r_b = await client.post(
                f"/api/v1/webhooks/github/{proj_b.id}",
                content=shared_body,
                headers={
                    "X-Hub-Signature-256": sig_b,
                    "X-GitHub-Event": "push",
                    "X-GitHub-Delivery": f"del-b-{uuid.uuid4().hex[:8]}",
                    "Content-Type": "application/json",
                },
            )
            assert r_b.status_code in (200, 202), r_b.text
    finally:
        limiter.enabled = prev_enabled
        _FAILED_SIG_BUCKETS.clear()
        _FAILED_SIG_IP_BUCKETS.clear()


# ---------------------------------------------------------------------------
# WS6b-0 (6): generated_test_sha256 Pre-Exec Persistence + Reset + Flag
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ws6b0_pre_exec_hash_persistence_reset_generated_and_using_edited_flag(
    client: AsyncClient, db_session: AsyncSession
):
    from app.services import analyzer_service
    from engine.execution.sandbox_client import SandboxUnavailableError

    uid_dev = uuid.uuid4()
    uid_tester = uuid.uuid4()
    dev = User(
        id=uid_dev,
        email=f"dev6b0_{uid_dev.hex[:8]}@example.com",
        hashed_password=get_password_hash("StrongPassword!123"),
        full_name="Dev User",
        role=UserRole.DEVELOPER,
        is_active=True,
        is_approved=True,
    )
    tester = User(
        id=uid_tester,
        email=f"test6b0_{uid_tester.hex[:8]}@example.com",
        hashed_password=get_password_hash("StrongPassword!123"),
        full_name="Tester User",
        role=UserRole.TESTER,
        is_active=True,
        is_approved=True,
    )
    proj = Project(
        id=uuid.uuid4(),
        name="Unit Reset Test Proj",
        repository_url="https://github.com/acme/unit-reset.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=uid_dev,
    )
    db_session.add_all([dev, tester, proj])
    await db_session.flush()
    db_session.add(ProjectMember(project_id=proj.id, user_id=uid_dev, role=UserRole.DEVELOPER))
    db_session.add(ProjectMember(project_id=proj.id, user_id=uid_tester, role=UserRole.TESTER))
    await db_session.commit()

    import shutil
    repo_dir = analyzer_service.SCRATCH_BASE_DIR / str(proj.id)
    try:
        repo_dir.mkdir(parents=True, exist_ok=True)
        (repo_dir / "calc.py").write_text("def add(x: int, y: int) -> int:\n    return x + y\n", encoding="utf-8")

        tester_headers = {"Authorization": f"Bearer {create_access_token(subject=tester.id, token_version=tester.token_version)}"}
        dev_headers = {"Authorization": f"Bearer {create_access_token(subject=dev.id, token_version=dev.token_version)}"}

        # 1. Even if sandbox fails during execution, generated_test_sha256 MUST already be persisted!
        with patch(
            "engine.execution.unit_test_executor.UnitTestExecutor.run_prepared_tests",
            side_effect=SandboxUnavailableError("simulated runner down"),
        ):
            r_down = await client.post(f"/api/v1/projects/{proj.id}/unit-tests/run", headers=tester_headers)
            assert r_down.status_code == 503

        gen_file = repo_dir / "tests" / "generated" / "astra" / "test_unit_astra.py"
        assert gen_file.is_file()
        expected_sha = hashlib.sha256(gen_file.read_bytes()).hexdigest()

        suite = (
            await db_session.execute(
                select(TestSuite).where(TestSuite.project_id == proj.id, TestSuite.name == "Multi-Layer Unit Test Suite")
            )
        ).scalar_one_or_none()
        assert suite is not None
        assert suite.generated_test_sha256 == expected_sha

        # 2. User edits generated file -> run returns using_edited_test_file == True
        gen_file.write_text("def test_user_edited():\n    assert False\n", encoding="utf-8")
        r_edited = await client.post(f"/api/v1/projects/{proj.id}/unit-tests/run", headers=tester_headers)
        assert r_edited.status_code == 200, r_edited.text
        assert r_edited.json()["using_edited_test_file"] is True

        # 3. TESTER forbidden on reset-generated; DEVELOPER allowed -> clears file & hash
        r_reset_403 = await client.post(f"/api/v1/projects/{proj.id}/unit-tests/reset-generated", headers=tester_headers)
        assert r_reset_403.status_code == 403

        r_reset_200 = await client.post(f"/api/v1/projects/{proj.id}/unit-tests/reset-generated", headers=dev_headers)
        assert r_reset_200.status_code == 200, r_reset_200.text
        assert not gen_file.exists()

        await db_session.refresh(suite)
        assert suite.generated_test_sha256 is None

        # 4. Subsequent run regenerates file, returns using_edited_test_file == False, and attributes GENERATED
        r_regen = await client.post(f"/api/v1/projects/{proj.id}/unit-tests/run", headers=tester_headers)
        assert r_regen.status_code == 200, r_regen.text
        assert r_regen.json()["using_edited_test_file"] is False
        assert gen_file.is_file()
        assert r_regen.json()["test_outcomes"]
        nodeid = r_regen.json()["test_outcomes"][0]["nodeid"]
        new_sha = hashlib.sha256(gen_file.read_bytes()).hexdigest()
        assert analyzer_service.detect_unit_test_origin(str(repo_dir), nodeid, generated_sha256=new_sha) == "GENERATED"
    finally:
        shutil.rmtree(repo_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# WS6b-0 (7): training_data_nature == REAL only when sample_count >= N
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ws6b0_training_data_nature_requires_min_real_rows(db_session: AsyncSession, tmp_path):
    from app.services.ml_service import MIN_REAL_TRAINING_ROWS

    assert MIN_REAL_TRAINING_ROWS >= 20
    uid = uuid.uuid4()
    user = User(
        id=uid,
        email=f"ml6b0_{uid.hex[:8]}@example.com",
        hashed_password=get_password_hash("StrongPassword!123"),
        full_name="ML User",
        role=UserRole.ADMIN,
        is_active=True,
    )
    proj = Project(
        id=uuid.uuid4(),
        name="ML Provenance Threshold Proj",
        repository_url="https://github.com/acme/ml-thresh.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=uid,
    )
    db_session.add_all([user, proj])
    await db_session.commit()

    # Artificially trained model with fewer than MIN_REAL_TRAINING_ROWS real rows (< 20)
    rows_small = [
        {
            "sample_id": f"s_{i}",
            "project_id": str(proj.id),
            "test_case_id": f"tc_{i % 3}",
            "test_run_id": f"run_{i}",
            "historical_failure_rate_prev": (i % 3) / 3.0,
            "recent_failure_rate_5runs": (i % 3) / 3.0,
            "transition_entropy_prev": 0.2,
            "avg_latency_prev_ms": 50.0 + i,
            "latency_std_prev_ms": 2.0,
            "category_severity_weight": 0.7,
            "target_failed": 1 if (i % 2) == 0 else 0,
        }
        for i in range(12)
    ]
    prio = XGBoostTestPrioritizer()
    prio.train(pd.DataFrame(rows_small))
    file_path = prio.save_model(str(proj.id), version="v1.0")

    small_art = MLModelArtifactModel(
        project_id=proj.id,
        model_name="test_prioritizer_xgboost",
        version="v1.0",
        dataset_version="v1.0",
        algorithm=prio.algorithm,
        metrics={"sample_count": 12, "training_data_nature": "REAL"},
        file_path=file_path,
        status="ACTIVE",
    )
    db_session.add(small_art)
    await db_session.commit()

    service = MLService(db_session)
    with patch("ml.dataset.builder.DatasetBuilder.build_project_dataset", return_value=pd.DataFrame(rows_small)):
        meta_small = await service.get_prioritized_test_cases_with_meta(proj.id)
        assert meta_small["is_trained"] is True
        assert meta_small["training_data_nature"] == "NONE"

    # Update artifact sample_count >= MIN_REAL_TRAINING_ROWS -> now REAL
    small_art.metrics = {"sample_count": MIN_REAL_TRAINING_ROWS, "training_data_nature": "REAL"}
    await db_session.commit()
    with patch("ml.dataset.builder.DatasetBuilder.build_project_dataset", return_value=pd.DataFrame(rows_small)):
        meta_real = await service.get_prioritized_test_cases_with_meta(proj.id)
        assert meta_real["training_data_nature"] == "REAL"

    # Explicit SIMULATED remains SIMULATED
    small_art.metrics = {"sample_count": 500, "training_data_nature": "SIMULATED"}
    await db_session.commit()
    with patch("ml.dataset.builder.DatasetBuilder.build_project_dataset", return_value=pd.DataFrame(rows_small)):
        meta_sim = await service.get_prioritized_test_cases_with_meta(proj.id)
        assert meta_sim["training_data_nature"] == "SIMULATED"
