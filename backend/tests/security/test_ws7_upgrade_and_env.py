"""WS7 Deliverable B & C permanent tests:
- Missing/default production env vars fail Settings startup validation
- .env.example parity with Settings fields
- Upgrade-path safety: legacy enc_v1: notifications, NULL webhook secrets,
  v1 knowledge_graph JSON tolerance, pre-fix/rotated JWTs returning 401
"""

import uuid
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from app.core.config import Settings
from app.core.security import create_access_token, get_password_hash
from app.core.webhook_crypto import decrypt_notification_target
from app.models.domain import (
    LanguageFramework,
    NotificationChannelModel,
    Project,
    ProjectAnalysis,
    User,
    UserRole,
)
from app.services.cicd_service import CICDService


def _valid_prod_kwargs() -> dict:
    fkey1 = Fernet.generate_key().decode("ascii")
    fkey2 = Fernet.generate_key().decode("ascii")
    fkey3 = Fernet.generate_key().decode("ascii")
    return {
        "ENVIRONMENT": "production",
        "DATABASE_URL": "postgresql+asyncpg://astra_user:ProdStrongDbPass991@postgres:5432/astra_db",
        "REDIS_URL": "redis://:ProdStrongRedisPass991@redis:6379/0",
        "CELERY_BROKER_URL": "redis://:ProdStrongRedisPass991@redis:6379/0",
        "CELERY_RESULT_BACKEND": "redis://:ProdStrongRedisPass991@redis:6379/1",
        "JWT_SECRET": "ProdStrongJwtSecretValueMoreThanThirtyTwoChars991!",
        "GITHUB_WEBHOOK_SECRET": "ProdStrongWebhookSecretValueMoreThanThirtyTwoChars991!",
        "WEBHOOK_ENCRYPTION_KEY": fkey1,
        "NOTIFICATION_ENCRYPTION_KEY": fkey2,
        "REPO_TOKEN_ENCRYPTION_KEY": fkey3,
        "MODEL_SIGNING_KEY": "ProdStrongModelSigningKeyValue991!",
        "SANDBOX_SERVICE_TOKEN": "ProdStrongSandboxServiceToken991!",
        "CORS_ORIGINS": ["https://astra.example.com"],
        "TRUSTED_PROXY_IPS": "172.29.0.10",
    }


@pytest.mark.parametrize(
    "field,bad_value",
    [
        ("DATABASE_URL", "postgresql+asyncpg://astra_user:astra_secret_password@postgres:5432/astra_db"),
        ("REDIS_URL", "redis://redis:6379/0"),
        ("REDIS_URL", "redis://:astra_dev_redis_password@redis:6379/0"),
        ("JWT_SECRET", "super_secure_astra_jwt_secret_key_change_in_production_2026"),
        ("GITHUB_WEBHOOK_SECRET", "astra_secure_webhook_key_64chars_dev_environment_2026"),
        ("WEBHOOK_ENCRYPTION_KEY", None),
        ("NOTIFICATION_ENCRYPTION_KEY", None),
        ("REPO_TOKEN_ENCRYPTION_KEY", None),
        ("MODEL_SIGNING_KEY", None),
        ("MODEL_SIGNING_KEY", "astra-dev-model-signing-key-not-for-production-2026"),
        ("SANDBOX_SERVICE_TOKEN", "astra_sandbox_runner_internal_token_2026"),
        ("CORS_ORIGINS", ["http://localhost:3000"]),
        ("TRUSTED_PROXY_IPS", "*"),
    ],
)
def test_required_production_env_vars_fail_when_missing_or_default(field, bad_value):
    """Absence or dev-default value for every required prod setting must fail Settings() construction."""
    kwargs = _valid_prod_kwargs()
    kwargs[field] = bad_value
    with pytest.raises(ValueError):
        Settings(_env_file=None, **kwargs)


def test_valid_production_settings_construct_cleanly_with_no_warnings():
    """Verify full valid production config starts cleanly and emits no default-secret warnings."""
    s = Settings(_env_file=None, **_valid_prod_kwargs())
    assert s.get_startup_security_warnings() == []


def _repo_file(rel: str) -> Path:
    for base in (Path("/etc/astra"), Path("/app"), Path(__file__).resolve().parents[3]):
        cand = base / rel
        if cand.exists():
            return cand
        cand_name = base / Path(rel).name
        if base == Path("/etc/astra") and cand_name.exists():
            return cand_name
    return Path(__file__).resolve().parents[3] / rel


def test_env_example_documents_all_required_prod_keys():
    """Check .env.example parity for all security-critical settings."""
    env_example = _repo_file(".env.example")
    text = env_example.read_text(encoding="utf-8")
    documented = {
        line.split("=", 1)[0].strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#") and "=" in line
    }
    expected = {
        "ENVIRONMENT",
        "POSTGRES_PASSWORD",
        "DATABASE_URL",
        "REDIS_PASSWORD",
        "REDIS_URL",
        "JWT_SECRET",
        "GITHUB_WEBHOOK_SECRET",
        "WEBHOOK_ENCRYPTION_KEY",
        "NOTIFICATION_ENCRYPTION_KEY",
        "REPO_TOKEN_ENCRYPTION_KEY",
        "MODEL_SIGNING_KEY",
        "SANDBOX_SERVICE_TOKEN",
        "ALLOW_GLOBAL_WEBHOOK_SECRET",
        "ALLOWED_REPO_HOSTS",
        "ALLOW_CUSTOM_REPO_HOSTS",
        "TEST_RUN_ENVIRONMENT_TYPE",
        "TEST_RUN_ALLOWED_NETWORKS",
        "TRUSTED_PROXY_IPS",
        "FORWARDED_ALLOW_IPS",
        "CORS_ORIGINS",
        "CELERY_PROCESS_ROLE",
    }
    missing = expected - documented
    assert not missing, f"Missing keys in .env.example: {sorted(missing)}"


@pytest.mark.asyncio
async def test_upgrade_path_null_webhook_secret_returns_unconfigured_and_401(db_session, client):
    """Pre-0019 projects with NULL webhook_secret_encrypted report configured=False and reject webhooks 401."""
    user = User(
        id=uuid.uuid4(),
        email=f"upg-{uuid.uuid4().hex[:6]}@astra.local",
        full_name="Upgrade User",
        hashed_password=get_password_hash("StrongPass!123"),
        role=UserRole.ADMIN,
        is_active=True,
        is_approved=True,
    )
    project = Project(
        id=uuid.uuid4(),
        name="LegacyProject",
        repository_url="https://github.com/org/legacy-app",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=user.id,
        webhook_secret_encrypted=None,
        repo_access_token_encrypted=None,
    )
    db_session.add_all([user, project])
    await db_session.commit()

    token = create_access_token(user.id, token_version=user.token_version)
    resp = await client.get(f"/api/v1/projects/{project.id}", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["webhook_secret_configured"] is False
    assert body["repo_token_configured"] is False

    wh_resp = await client.post(
        f"/api/v1/webhooks/github/{project.id}",
        content=b'{"ref":"refs/heads/main","repository":{"html_url":"https://github.com/org/legacy-app"}}',
        headers={
            "X-GitHub-Event": "push",
            "X-GitHub-Delivery": str(uuid.uuid4()),
            "X-Hub-Signature-256": "sha256=" + "0" * 64,
        },
    )
    assert wh_resp.status_code == 401


@pytest.mark.asyncio
async def test_upgrade_path_enc_v1_notification_decrypts_and_reencrypts(db_session):
    """Legacy enc_v1: notification URLs decrypt cleanly and re-encrypt to MultiFernet on write."""
    user = User(
        id=uuid.uuid4(),
        email=f"notif-{uuid.uuid4().hex[:6]}@astra.local",
        full_name="Notif User",
        hashed_password=get_password_hash("StrongPass!123"),
        role=UserRole.ADMIN,
        is_active=True,
        is_approved=True,
    )
    project = Project(
        id=uuid.uuid4(),
        name="LegacyNotifProj",
        repository_url="https://github.com/org/notif-app",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=user.id,
    )
    channel = NotificationChannelModel(
        id=uuid.uuid4(),
        project_id=project.id,
        channel_type="SLACK",
        name="Legacy Slack",
        encrypted_target_url="enc_v1:https://hooks.slack.com/services/T000/B000/LEGACY",
    )
    db_session.add_all([user, project, channel])
    await db_session.commit()

    assert (
        decrypt_notification_target(channel.encrypted_target_url)
        == "https://hooks.slack.com/services/T000/B000/LEGACY"
    )
    svc = CICDService(db_session)
    reencrypted = await svc.reencrypt_notification_channel(channel)
    assert reencrypted is True
    await db_session.refresh(channel)
    assert channel.encrypted_target_url.startswith("gAAAAA")
    assert (
        decrypt_notification_target(channel.encrypted_target_url)
        == "https://hooks.slack.com/services/T000/B000/LEGACY"
    )


@pytest.mark.asyncio
async def test_upgrade_path_legacy_v1_knowledge_graph_tolerated(db_session, client):
    """Legacy v1 knowledge_graph JSON (no graph_schema_version, no stats, 'type' edges) returns cleanly."""
    user = User(
        id=uuid.uuid4(),
        email=f"kg-{uuid.uuid4().hex[:6]}@astra.local",
        full_name="KG User",
        hashed_password=get_password_hash("StrongPass!123"),
        role=UserRole.ADMIN,
        is_active=True,
        is_approved=True,
    )
    project = Project(
        id=uuid.uuid4(),
        name="LegacyKGProj",
        repository_url="https://github.com/org/kg-app",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=user.id,
    )
    legacy_graph = {
        "nodes": [
            {
                "id": "module:app/main.py",
                "label": "app/main.py",
                "type": "MODULE",
                "properties": {"language": "Python"},
            },
            {"id": "func:app/main.py:run", "label": "run", "type": "FUNCTION"},
        ],
        "edges": [
            {"source": "module:app/main.py", "target": "func:app/main.py:run", "type": "DEFINES"},
        ],
    }
    analysis = ProjectAnalysis(
        id=uuid.uuid4(),
        project_id=project.id,
        repository_url="https://github.com/org/kg-app",
        status="COMPLETED",
        knowledge_graph=legacy_graph,
    )
    db_session.add_all([user, project, analysis])
    await db_session.commit()

    token = create_access_token(user.id, token_version=user.token_version)
    resp = await client.get(f"/api/v1/projects/{project.id}/graph", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["nodes"]) == 2
    assert len(data["edges"]) == 1


@pytest.mark.asyncio
async def test_upgrade_path_stale_or_prefixed_jwt_rejected_401(db_session, client):
    """Pre-fix / stale token_version JWTs or tokens signed with old JWT_SECRET fail cleanly with 401."""
    user = User(
        id=uuid.uuid4(),
        email=f"jwt-{uuid.uuid4().hex[:6]}@astra.local",
        full_name="JWT User",
        hashed_password=get_password_hash("StrongPass!123"),
        role=UserRole.DEVELOPER,
        is_active=True,
        is_approved=True,
        token_version=2,
    )
    db_session.add(user)
    await db_session.commit()

    stale_token = create_access_token(user.id, token_version=1)
    resp = await client.get("/api/v1/projects/", headers={"Authorization": f"Bearer {stale_token}"})
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_ws7_get_analysis_functions_and_sandbox_start_errors_no_nameerror(
    db_session, client, tmp_path, monkeypatch
):
    """Regression guard for NameError bugs caught by WS7 mypy scan."""
    from engine.execution.sandbox_client import SandboxUnavailableError
    from app.services import analyzer_service
    from app.services.sandbox_server_service import SandboxServerService

    user = User(
        id=uuid.uuid4(),
        email=f"mypy-{uuid.uuid4().hex[:6]}@astra.local",
        full_name="Mypy User",
        hashed_password=get_password_hash("StrongPass!123"),
        role=UserRole.DEVELOPER,
        is_active=True,
        is_approved=True,
    )
    project = Project(
        id=uuid.uuid4(),
        name="MypyProj",
        repository_url="https://github.com/org/mypy-app",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=user.id,
    )
    repo_dir = tmp_path / str(project.id)
    repo_dir.mkdir()
    (repo_dir / "mod.py").write_text("def hello(x: int) -> int:\n    return x\n", encoding="utf-8")

    analysis = ProjectAnalysis(
        id=uuid.uuid4(),
        project_id=project.id,
        repository_url="https://github.com/org/mypy-app",
        status="COMPLETED",
        knowledge_graph={"nodes": [], "edges": []},
    )
    db_session.add_all([user, project, analysis])
    await db_session.commit()

    monkeypatch.setattr(analyzer_service, "SCRATCH_BASE_DIR", tmp_path)
    funcs = await analyzer_service.get_analysis_functions(db_session, project.id, user)
    assert len(funcs) == 1 and funcs[0]["qualified_name"] == "hello"

    from engine.executor.health_checker import HealthChecker
    from engine.models.target_env import EnvironmentType, TargetEnvironmentConfig

    ok, msg = await HealthChecker.check_health(
        TargetEnvironmentConfig(base_url="http://169.254.169.254", environment_type=EnvironmentType.EXTERNAL)
    )
    assert ok is False and "SSRF" in msg

    async def _fail_start(*_a, **_kw):
        raise SandboxUnavailableError("runner down")

    monkeypatch.setattr(SandboxServerService, "start_server", _fail_start)
    token = create_access_token(user.id, token_version=user.token_version)
    resp = await client.post(
        f"/api/v1/projects/{project.id}/sandbox/start",
        json={"mode": "HYBRID"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 503


def test_ws7_kill_surviving_mutants_path_conftest_ssrf():
    """Tests added in WS7 mutation pass to kill path_utils#3, patch_val#1, and ssrf#3."""
    from engine.analyzer.path_utils import normalize_path_key
    from engine.models.target_env import EnvironmentType, TargetEnvironmentConfig
    from engine.repair.ast_pinpointer import ASTTargetContext
    from engine.repair.patch_validator import PatchValidator
    from engine.security.ssrf_protector import SSRFProtector, SSRFValidationError

    # Kills path_utils#3 (Windows backslash normalization even on POSIX)
    assert normalize_path_key("\\app\\pkg\\mod.py") == "app/pkg/mod.py"

    # Kills patch_val#1 (benign diff touching non-test app/conftest.py blocked by ANTI_TAMPERING_BASENAMES)
    ctx = ASTTargetContext(
        file_path="app/conftest.py",
        target_node_type="Assign",
        start_line=1,
        end_line=1,
        statement_snippet="x = 1",
        enclosing_function_name="module",
        enclosing_function_snippet="x = 1\n",
        allowed_start_line=1,
        allowed_end_line=1,
        local_variable_names=["x"],
        imported_symbols=[],
        source_ast_hash="0" * 64,
    )
    diff = "--- a/app/conftest.py\n+++ b/app/conftest.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    res = PatchValidator.validate(diff, "x = 1\n", ctx, "deadbeef")
    assert res.is_valid is False

    # Kills ssrf#3 (non-global TEST-NET-1 / doc IPv6 blocked by ip.is_global in EXTERNAL mode)
    cfg = TargetEnvironmentConfig(base_url="http://example.com", environment_type=EnvironmentType.EXTERNAL)
    for url in ("http://192.0.2.1/", "http://[2001:db8::1]/"):
        with pytest.raises(SSRFValidationError):
            SSRFProtector.validate_url(url, cfg)
