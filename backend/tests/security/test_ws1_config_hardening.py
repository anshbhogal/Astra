"""WS1 security tests: production config fail-fast, 500 handler hardening, and export auth."""

import json
import os
import subprocess
import sys
import uuid
import logging
import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from app.core.config import Settings, settings
from app.core.security import create_access_token, get_password_hash
from app.main import unhandled_exception_handler
from app.models.domain import LanguageFramework, Project, QualityReportModel, User, UserRole


def test_production_rejects_dev_default_secrets():
    """Production/staging environments must refuse known dev defaults or placeholder secrets."""
    with pytest.raises(ValidationError):
        Settings(ENVIRONMENT="production")

    with pytest.raises(ValidationError):
        Settings(
            ENVIRONMENT="staging",
            JWT_SECRET="a_real_random_jwt_secret_key_that_is_over_32_chars_long_1234",
            GITHUB_WEBHOOK_SECRET="a_real_random_webhook_secret_key_for_staging_use_only_1234",
            SANDBOX_SERVICE_TOKEN="astra_sandbox_runner_internal_token_2026",
            DATABASE_URL="postgresql+asyncpg://astra_user:StrongProdPass99@postgres:5432/astra_db",
        )

    with pytest.raises(ValidationError):
        Settings(
            ENVIRONMENT="production",
            JWT_SECRET="a_real_random_jwt_secret_key_that_is_over_32_chars_long_1234",
            GITHUB_WEBHOOK_SECRET="a_real_random_webhook_secret_key_for_prod_use_only_1234",
            SANDBOX_SERVICE_TOKEN="strong_prod_sandbox_token_value_987654321",
            DATABASE_URL="postgresql+asyncpg://astra_user:astra_secret_password@postgres:5432/astra_db",
        )

    # Strong non-default secrets in production must succeed
    from cryptography.fernet import Fernet
    prod = Settings(
        ENVIRONMENT="production",
        JWT_SECRET="prod_jwt_key_with_high_entropy_32plus_chars_xyz987",
        GITHUB_WEBHOOK_SECRET="prod_webhook_secret_with_high_entropy_xyz987",
        SANDBOX_SERVICE_TOKEN="prod_sandbox_token_with_high_entropy_xyz987",
        WEBHOOK_ENCRYPTION_KEY=Fernet.generate_key().decode("ascii"),
        NOTIFICATION_ENCRYPTION_KEY=Fernet.generate_key().decode("ascii"),
        REPO_TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode("ascii"),
        MODEL_SIGNING_KEY="prod_model_signing_key_with_high_entropy_xyz987",
        REDIS_URL="redis://:prod_strong_redis_pass_987@redis:6379/0",
        DATABASE_URL="postgresql+asyncpg://astra_user:StrongProdPass99@postgres:5432/astra_db",
        CORS_ORIGINS=["https://app.astra.example.com"],
    )
    assert prod.ENVIRONMENT == "production"

    # Development still permits defaults
    dev = Settings(ENVIRONMENT="development")
    assert dev.ENVIRONMENT == "development"


@pytest.mark.asyncio
async def test_unhandled_500_handler_redacts_exception_and_stops_origin_reflection():
    """500 handler must return generic error + request_id and never reflect arbitrary Origin."""
    evil_scope = {
        "type": "http",
        "method": "GET",
        "path": "/boom",
        "headers": [(b"origin", b"https://evil.example")],
    }
    resp = await unhandled_exception_handler(
        Request(evil_scope),
        RuntimeError("postgresql://user:s3cr3t@postgres:5432/db failed"),
    )
    assert resp.status_code == 500
    assert resp.headers.get("access-control-allow-origin") != "https://evil.example"
    body = resp.body.decode("utf-8")
    data = json.loads(body)
    assert "s3cr3t" not in body
    assert "error" not in data
    assert uuid.UUID(data["request_id"])

    allowed_origin = settings.CORS_ORIGINS[0]
    ok_scope = {
        "type": "http",
        "method": "GET",
        "path": "/boom",
        "headers": [(b"origin", allowed_origin.encode("utf-8"))],
    }
    ok_resp = await unhandled_exception_handler(Request(ok_scope), RuntimeError("boom"))
    assert ok_resp.headers.get("access-control-allow-origin") == allowed_origin


@pytest.mark.asyncio
async def test_report_export_rejects_query_token_and_accepts_bearer_header(
    client: AsyncClient, db_session: AsyncSession
):
    """Report export must reject ?token= query parameter and authenticate via Authorization header."""
    user = User(
        email=f"exporter_{uuid.uuid4().hex[:6]}@astra.local",
        hashed_password=get_password_hash("ValidPass123!"),
        full_name="Exporter",
        role=UserRole.DEVELOPER,
        is_active=True,
        is_approved=True,
    )
    db_session.add(user)
    await db_session.flush()

    proj = Project(
        name="Export Project",
        repository_url="https://github.com/org/export-proj",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=user.id,
    )
    db_session.add(proj)
    await db_session.flush()

    report = QualityReportModel(
        project_id=proj.id,
        title="Audit Report",
        quality_score=95.0,
        html_content="<html><body>ok</body></html>",
        summary_metrics={"total_tests": 1},
        sha256_hash="a" * 64,
    )
    db_session.add(report)
    await db_session.commit()

    token = create_access_token(subject=user.id, token_version=user.token_version)

    # Query-string ?token= must be rejected
    r_query = await client.get(f"/api/v1/analytics/reports/{report.id}/export?format=html&token={token}")
    assert r_query.status_code == 401

    # Authorization: Bearer header must succeed
    r_hdr = await client.get(
        f"/api/v1/analytics/reports/{report.id}/export?format=html",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r_hdr.status_code == 200
    assert "<html>" in r_hdr.text


def test_subprocess_startup_fails_in_production_with_default_secret():
    """Real process import of app.main must abort when ENVIRONMENT=production and a default secret is used."""
    env = os.environ.copy()
    env["ENVIRONMENT"] = "production"
    env["JWT_SECRET"] = "prod_jwt_key_with_high_entropy_32plus_chars_xyz987"
    env["GITHUB_WEBHOOK_SECRET"] = "prod_webhook_secret_with_high_entropy_xyz987"
    env["SANDBOX_SERVICE_TOKEN"] = "astra_sandbox_runner_internal_token_2026"
    env["DATABASE_URL"] = "postgresql+asyncpg://astra_user:StrongProdPass99@postgres:5432/astra_db"

    proc = subprocess.run(
        [sys.executable, "-c", "import app.main"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode != 0
    assert "SANDBOX_SERVICE_TOKEN" in proc.stderr or "ValidationError" in proc.stderr


@pytest.mark.asyncio
async def test_startup_logs_loud_warnings_when_env_unset_or_defaults_used(monkeypatch, caplog):
    """Lifespan startup must log loud WARNINGs when ENVIRONMENT is unset or default secrets remain."""
    from app.core.config import Settings
    from app.main import app, lifespan

    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.setattr("app.main.settings", Settings(_env_file=None))
    caplog.set_level(logging.WARNING)
    async with lifespan(app):
        pass

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    joined = "\n".join(warnings)
    assert "ENVIRONMENT" in joined and "unset" in joined.lower()
    assert "JWT_SECRET" in joined
    assert "GITHUB_WEBHOOK_SECRET" in joined
    assert "SANDBOX_SERVICE_TOKEN" in joined
    assert "astra_secret_password" not in joined
    assert "super_secure_astra" not in joined

    # Clean production config logs zero default-secret / unset-env warnings
    caplog.clear()
    from cryptography.fernet import Fernet
    monkeypatch.setenv("ENVIRONMENT", "production")
    clean_prod = Settings(
        ENVIRONMENT="production",
        JWT_SECRET="prod_jwt_key_with_high_entropy_32plus_chars_xyz987",
        GITHUB_WEBHOOK_SECRET="prod_webhook_secret_with_high_entropy_xyz987",
        SANDBOX_SERVICE_TOKEN="prod_sandbox_token_with_high_entropy_xyz987",
        WEBHOOK_ENCRYPTION_KEY=Fernet.generate_key().decode("ascii"),
        NOTIFICATION_ENCRYPTION_KEY=Fernet.generate_key().decode("ascii"),
        REPO_TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode("ascii"),
        MODEL_SIGNING_KEY="prod_model_signing_key_with_high_entropy_xyz987",
        REDIS_URL="redis://:prod_strong_redis_pass_987@redis:6379/0",
        DATABASE_URL="postgresql+asyncpg://astra_user:StrongProdPass99@postgres:5432/astra_db",
        CORS_ORIGINS=["https://app.astra.example.com"],
    )
    assert clean_prod.get_startup_security_warnings() == []


def test_startup_warning_respects_dotenv_via_model_fields_set(monkeypatch, tmp_path):
    """ENVIRONMENT defined in .env must not emit an unset-ENVIRONMENT warning even when absent from os.environ."""
    from app.core.config import Settings

    monkeypatch.delenv("ENVIRONMENT", raising=False)

    s_unset = Settings(_env_file=None)
    assert "ENVIRONMENT" not in s_unset.model_fields_set
    assert any("ENVIRONMENT" in w and "unset" in w.lower() for w in s_unset.get_startup_security_warnings())

    dotenv_path = tmp_path / ".env"
    dotenv_path.write_text("ENVIRONMENT=development\n", encoding="utf-8")
    s_from_env_file = Settings(_env_file=dotenv_path)
    assert "ENVIRONMENT" in s_from_env_file.model_fields_set
    assert not any("ENVIRONMENT" in w and "unset" in w.lower() for w in s_from_env_file.get_startup_security_warnings())

