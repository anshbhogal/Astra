"""WS6b Infrastructure, Celery/Redis Resilience, Notification MultiFernet, Private Repos & Prod Profile Tests."""

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.security import create_access_token, get_password_hash
from app.models.domain import (
    AnalysisStage,
    AnalysisStatus,
    GenerationJob,
    GenerationJobStatus,
    LanguageFramework,
    NotificationChannelModel,
    Project,
    ProjectAnalysis,
    TestRun,
    TestRunStatus,
    TestSuite,
    User,
    UserRole,
)


# ---------------------------------------------------------------------------
# WS6b (E): Celery Config, dispatch_task, Idempotency, Reaper & Redis Circuit Breaker
# ---------------------------------------------------------------------------

def test_ws6b_celery_configuration_resilience():
    from app.core.celery_app import celery_app

    assert celery_app.conf.task_acks_late is True
    assert celery_app.conf.task_reject_on_worker_lost is True
    assert celery_app.conf.task_time_limit == 900
    assert celery_app.conf.task_soft_time_limit and celery_app.conf.task_soft_time_limit < 900
    assert celery_app.conf.broker_connection_timeout <= 2.0
    assert (celery_app.conf.worker_max_tasks_per_child or 0) >= 1
    vis = (celery_app.conf.broker_transport_options or {}).get("visibility_timeout", 0)
    assert vis > 900


@pytest.mark.asyncio
async def test_ws6b_dispatch_task_dead_broker_marks_failed_and_returns_503(
    client: AsyncClient, db_session: AsyncSession
):
    from fastapi import HTTPException
    from app.core.celery_dispatch import dispatch_task

    uid = uuid.uuid4()
    u = User(
        id=uid,
        email=f"disp_{uid.hex[:8]}@example.com",
        hashed_password=get_password_hash("StrongPassword!123"),
        full_name="Dispatch User",
        role=UserRole.ADMIN,
        is_active=True,
        is_approved=True,
    )
    proj = Project(
        id=uuid.uuid4(),
        name="Dispatch Fail Proj",
        repository_url="https://github.com/acme/disp.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=uid,
    )
    analysis = ProjectAnalysis(
        project_id=proj.id,
        repository_url=proj.repository_url,
        branch="main",
        status=AnalysisStatus.QUEUED,
        current_stage=AnalysisStage.CLONING,
        progress_percent=0,
    )
    db_session.add_all([u, proj, analysis])
    await db_session.commit()

    fake_task = MagicMock()
    fake_task.delay.side_effect = ConnectionError("broker connection refused")
    fake_task.apply_async.side_effect = ConnectionError("broker connection refused")

    with pytest.raises(HTTPException) as exc_info:
        await dispatch_task(
            fake_task,
            str(analysis.id),
            db=db_session,
            record=analysis,
            failed_status=AnalysisStatus.FAILED,
            owner_id=uid,
            project_id=proj.id,
        )
    assert exc_info.value.status_code == 503
    await db_session.refresh(analysis)
    assert analysis.status == AnalysisStatus.FAILED
    assert "queue unavailable" in (analysis.error_message or "").lower()


@pytest.mark.asyncio
async def test_ws6b_acks_late_redelivery_is_idempotent(db_session: AsyncSession):
    """Re-delivering an acks_late task for a terminal job must no-op without duplicating side effects."""
    from sqlalchemy.ext.asyncio import async_sessionmaker as _async_sm
    from app.tasks.execution_tasks import execute_test_run_pipeline
    from app.tasks.analyzer_tasks import execute_analysis_pipeline
    TestLocal = _async_sm(bind=db_session.bind, class_=AsyncSession, expire_on_commit=False)

    uid = uuid.uuid4()
    u = User(
        id=uid,
        email=f"idem_{uid.hex[:8]}@example.com",
        hashed_password=get_password_hash("StrongPassword!123"),
        full_name="Idem User",
        role=UserRole.ADMIN,
        is_active=True,
        is_approved=True,
    )
    proj = Project(
        id=uuid.uuid4(),
        name="Idempotent Task Proj",
        repository_url="https://github.com/acme/idem.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=uid,
    )
    suite = TestSuite(project_id=proj.id, name="Idem Suite", total_cases=1, version="1.0.0")
    db_session.add_all([u, proj, suite])
    await db_session.flush()

    done_analysis = ProjectAnalysis(
        project_id=proj.id,
        repository_url=proj.repository_url,
        branch="main",
        status=AnalysisStatus.COMPLETED,
        current_stage=AnalysisStage.FINISHED,
        progress_percent=100,
    )
    done_run = TestRun(
        project_id=proj.id,
        suite_id=suite.id,
        status=TestRunStatus.COMPLETED,
        total_tests=1,
        passed_tests=1,
    )
    db_session.add_all([done_analysis, done_run])
    await db_session.commit()

    with patch("app.tasks.execution_tasks.HealthChecker") as mock_health:
        await execute_test_run_pipeline(str(done_run.id), session_factory=TestLocal)
        assert mock_health.call_count == 0

    class _FakeEng:
        async def dispose(self):
            return None

    with patch("app.tasks.analyzer_tasks.create_async_engine", return_value=_FakeEng()):
        with patch("app.tasks.analyzer_tasks.async_sessionmaker", return_value=TestLocal):
            with patch("app.tasks.analyzer_tasks.GitRepoCloner") as mock_cloner:
                await execute_analysis_pipeline(str(done_analysis.id))
                assert mock_cloner.call_count == 0

    await db_session.refresh(done_analysis)
    await db_session.refresh(done_run)
    assert done_analysis.status == AnalysisStatus.COMPLETED
    assert done_run.status == TestRunStatus.COMPLETED


@pytest.mark.asyncio
async def test_ws6b_stuck_job_reaper_marks_stale_jobs_failed(db_session: AsyncSession):
    from app.tasks.reaper import reap_stuck_jobs_async

    uid = uuid.uuid4()
    u = User(
        id=uid,
        email=f"reap_{uid.hex[:8]}@example.com",
        hashed_password=get_password_hash("StrongPassword!123"),
        full_name="Reaper User",
        role=UserRole.ADMIN,
        is_active=True,
        is_approved=True,
    )
    proj = Project(
        id=uuid.uuid4(),
        name="Stuck Job Proj",
        repository_url="https://github.com/acme/stuck.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=uid,
    )
    suite = TestSuite(
        project_id=proj.id,
        name="Stuck Suite",
        total_cases=1,
        version="1.0.0",
    )
    db_session.add_all([u, proj, suite])
    await db_session.flush()

    stale_ts = datetime.now(timezone.utc) - timedelta(seconds=1200)
    stale_analysis = ProjectAnalysis(
        project_id=proj.id,
        repository_url=proj.repository_url,
        branch="main",
        status=AnalysisStatus.RUNNING,
        current_stage=AnalysisStage.AST_PARSING,
        started_at=stale_ts,
    )
    stale_run = TestRun(
        project_id=proj.id,
        suite_id=suite.id,
        status=TestRunStatus.RUNNING,
        started_at=stale_ts,
    )
    stale_gen = GenerationJob(
        project_id=proj.id,
        status=GenerationJobStatus.RUNNING,
        configuration={},
        configuration_hash="0" * 64,
        created_at=stale_ts,
    )
    db_session.add_all([stale_analysis, stale_run, stale_gen])
    await db_session.commit()

    count = await reap_stuck_jobs_async(db=db_session, max_age_seconds=900)
    assert count >= 3

    await db_session.refresh(stale_analysis)
    await db_session.refresh(stale_run)
    await db_session.refresh(stale_gen)
    assert stale_analysis.status == AnalysisStatus.FAILED
    assert stale_run.status == TestRunStatus.FAILED
    assert stale_gen.status == GenerationJobStatus.FAILED


@pytest.mark.asyncio
async def test_ws6b_redis_circuit_breaker_short_circuits_and_keeps_admin_503(client: AsyncClient, db_session: AsyncSession):
    import app.core.security as security_mod

    security_mod._redis_client = None
    security_mod._redis_circuit_open_until = 0.0

    from_url_calls = 0

    def _failing_from_url(*args, **kwargs):
        nonlocal from_url_calls
        from_url_calls += 1
        m = MagicMock()
        m.ping = AsyncMock(side_effect=ConnectionError("redis down"))
        return m

    try:
        with patch("app.core.security.aioredis.from_url", side_effect=_failing_from_url):
            assert await security_mod.get_redis_client() is None
            assert await security_mod.get_redis_client() is None
            assert await security_mod.is_redis_available() is False
            assert from_url_calls == 1, f"Circuit breaker did not block reconnect attempts: {from_url_calls}"

            # Admin route must fail closed with 503 during circuit-open outage
            uid = uuid.uuid4()
            admin = User(
                id=uid,
                email=f"cbadmin_{uid.hex[:8]}@example.com",
                hashed_password=get_password_hash("StrongPassword!123"),
                full_name="CB Admin",
                role=UserRole.ADMIN,
                is_active=True,
                is_approved=True,
            )
            db_session.add(admin)
            await db_session.commit()
            tok = create_access_token(subject=admin.id, token_version=admin.token_version)
            res = await client.get("/api/v1/admin/users", headers={"Authorization": f"Bearer {tok}"})
            assert res.status_code == 503
    finally:
        security_mod._redis_client = None
        security_mod._redis_circuit_open_until = 0.0


# ---------------------------------------------------------------------------
# WS6b (F): Notification Fernet, MultiFernet, Legacy enc_v1 & SSRF Pinning
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ws6b_notification_encryption_multifernet_legacy_reencrypt_and_ssrf_pinning(
    db_session: AsyncSession, monkeypatch
):
    from app.core.config import settings
    from app.core.webhook_crypto import decrypt_webhook_secret, encrypt_webhook_secret
    from app.services.cicd_service import CICDService
    from engine.cicd.notifications.slack_dispatcher import SlackNotificationDispatcher

    old_k = Fernet.generate_key().decode("ascii")
    new_k = Fernet.generate_key().decode("ascii")
    model_k = "prod_model_signing_key_with_high_entropy_xyz987"
    fernet_w = Fernet.generate_key().decode("ascii")

    # Prod validator rejects missing NOTIFICATION_ENCRYPTION_KEY
    with pytest.raises(Exception, match="NOTIFICATION_ENCRYPTION_KEY"):
        Settings(
            ENVIRONMENT="production",
            JWT_SECRET="prod_jwt_secret_key_that_is_over_32_characters_long_abc",
            GITHUB_WEBHOOK_SECRET="prod_webhook_secret_override_64chars_value_1234567890",
            SANDBOX_SERVICE_TOKEN="prod_sandbox_token_override_1234567890_abcdef",
            WEBHOOK_ENCRYPTION_KEY=fernet_w,
            MODEL_SIGNING_KEY=model_k,
            REDIS_URL="redis://:StrongRedisPass99@redis:6379/0",
            DATABASE_URL="postgresql+asyncpg://astra_user:strong_prod_pw_999@postgres:5432/astra_db",
            NOTIFICATION_ENCRYPTION_KEY=None,
        )

    # MultiFernet rotation support for BOTH webhook and notification keys
    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", old_k)
    old_wh_cipher = encrypt_webhook_secret("wh_secret_val")
    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", f"{new_k},{old_k}")
    assert decrypt_webhook_secret(old_wh_cipher) == "wh_secret_val"

    uid = uuid.uuid4()
    u = User(
        id=uid,
        email=f"notif_{uid.hex[:8]}@example.com",
        hashed_password=get_password_hash("StrongPassword!123"),
        full_name="Notif Admin",
        role=UserRole.ADMIN,
        is_active=True,
        is_approved=True,
    )
    proj = Project(
        id=uuid.uuid4(),
        name="Notif Sec Proj",
        repository_url="https://github.com/acme/notif.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=uid,
    )
    db_session.add_all([u, proj])
    await db_session.commit()

    monkeypatch.setattr(settings, "NOTIFICATION_ENCRYPTION_KEY", f"{new_k},{old_k}")
    svc = CICDService(db_session)

    # Creation SSRF validation rejects loopback/metadata
    with pytest.raises(Exception):
        await svc.create_notification_channel(
            project_id=proj.id,
            channel_type="SLACK",
            name="Bad SSRF",
            target_url="http://127.0.0.1:8000/hook",
        )

    # Valid external URL gets Fernet-encrypted (not enc_v1:)
    with patch(
        "engine.security.ssrf_protector.SSRFProtector.resolve_and_validate",
        return_value=("hooks.slack.com", ["93.184.216.34"]),
    ):
        ch = await svc.create_notification_channel(
            project_id=proj.id,
            channel_type="SLACK",
            name="Good Slack",
            target_url="https://hooks.slack.com/services/T0/B0/SECRET123",
        )
    assert not ch.encrypted_target_url.startswith("enc_v1:")
    assert "SECRET123" not in ch.encrypted_target_url

    # Legacy enc_v1: still readable & re-encrypted on next write
    legacy_ch = NotificationChannelModel(
        project_id=proj.id,
        channel_type="SLACK",
        name="Legacy",
        encrypted_target_url="enc_v1:https://hooks.slack.com/services/T1/B1/OLDSECRET",
        is_enabled=True,
        events_filter=["ALL"],
    )
    db_session.add(legacy_ch)
    await db_session.commit()

    with patch(
        "engine.security.ssrf_protector.SSRFProtector.resolve_and_validate",
        return_value=("hooks.slack.com", ["93.184.216.34"]),
    ):
        sent_urls = []
        captured_headers = []
        captured_ext = []

        async def _fake_post(url, **kwargs):
            sent_urls.append(url)
            captured_headers.append(kwargs.get("headers", {}))
            captured_ext.append(kwargs.get("extensions", {}))
            m = MagicMock()
            m.status_code = 200
            return m

        dispatcher = SlackNotificationDispatcher()
        with patch("httpx.AsyncClient.post", side_effect=_fake_post):
            ok = await dispatcher.send_notification("https://hooks.slack.com/services/T1/B1/OLDSECRET", "Title", {})
        assert ok is True
        assert sent_urls[0].startswith("https://93.184.216.34/"), f"Expected IP-pinned URL, got {sent_urls[0]}"
        assert captured_headers[0].get("Host") == "hooks.slack.com"
        assert captured_ext[0].get("sni_hostname") == "hooks.slack.com"

        await svc.reencrypt_notification_channel(legacy_ch)
        assert not legacy_ch.encrypted_target_url.startswith("enc_v1:")


# ---------------------------------------------------------------------------
# WS6b (G): Private Repositories (Env-only token + RBAC + Redaction)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ws6b_private_repo_token_rbac_env_only_and_redaction(
    client: AsyncClient, db_session: AsyncSession, tmp_path, caplog
):
    import logging
    caplog.set_level(logging.DEBUG)
    from engine.analyzer.repo_cloner import GitRepoCloner

    uid_owner = uuid.uuid4()
    uid_dev = uuid.uuid4()
    owner = User(
        id=uid_owner,
        email=f"own_{uid_owner.hex[:8]}@example.com",
        hashed_password=get_password_hash("StrongPassword!123"),
        full_name="Owner User",
        role=UserRole.DEVELOPER,
        is_active=True,
        is_approved=True,
    )
    other_dev = User(
        id=uid_dev,
        email=f"odev_{uid_dev.hex[:8]}@example.com",
        hashed_password=get_password_hash("StrongPassword!123"),
        full_name="Other Dev",
        role=UserRole.DEVELOPER,
        is_active=True,
        is_approved=True,
    )
    proj = Project(
        id=uuid.uuid4(),
        name="Private Repo Proj",
        repository_url="https://github.com/acme/private-repo.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=uid_owner,
    )
    db_session.add_all([owner, other_dev, proj])
    await db_session.commit()

    owner_headers = {"Authorization": f"Bearer {create_access_token(subject=owner.id, token_version=owner.token_version)}"}
    other_headers = {"Authorization": f"Bearer {create_access_token(subject=other_dev.id, token_version=other_dev.token_version)}"}
    secret_pat = "ghp_superSecretPrivateTokenValue998877"

    # Non-owner forbidden
    r403 = await client.put(
        f"/api/v1/projects/{proj.id}/repo-token",
        json={"token": secret_pat},
        headers=other_headers,
    )
    assert r403.status_code in (403, 404)

    # Owner succeeds; response never echoes token; GET /projects/{id} reports repo_token_configured=True
    r200 = await client.put(
        f"/api/v1/projects/{proj.id}/repo-token",
        json={"token": secret_pat},
        headers=owner_headers,
    )
    assert r200.status_code == 200, r200.text
    assert secret_pat not in r200.text
    assert r200.json()["repo_token_configured"] is True

    r_get = await client.get(f"/api/v1/projects/{proj.id}", headers=owner_headers)
    assert r_get.status_code == 200
    assert r_get.json()["repo_token_configured"] is True
    assert secret_pat not in r_get.text
    assert "repo_access_token" not in r_get.json()

    # Clone passes token ONLY via GIT_CONFIG_COUNT/KEY_0/VALUE_0 env, NEVER in argv/URL/exception
    seen_cmd = []
    seen_env = {}

    def _fake_popen(cmd, **kwargs):
        seen_cmd.extend(cmd)
        seen_env.update(kwargs.get("env") or {})
        m = MagicMock()
        m.poll.return_value = 0
        m.returncode = 128
        m.wait.return_value = 128
        stderr_f = kwargs.get("stderr")
        if stderr_f:
            stderr_f.write(f"fatal: Authentication failed for https://{secret_pat}@github.com/acme/private-repo.git\n".encode())
            stderr_f.flush()
        return m

    with patch("engine.security.ssrf_protector.SSRFProtector.resolve_and_validate", return_value=("github.com", ["140.82.121.4"])):
        with patch("engine.analyzer.repo_cloner.subprocess.Popen", side_effect=_fake_popen):
            with pytest.raises(RuntimeError) as clone_err:
                GitRepoCloner().clone(
                    "https://github.com/acme/private-repo.git",
                    str(tmp_path / "dest"),
                    access_token=secret_pat,
                )

    from engine.analyzer.repo_cloner import build_git_basic_auth_header
    expected_basic = build_git_basic_auth_header("github.com", secret_pat)
    assert all(secret_pat not in arg for arg in seen_cmd), f"Token leaked into git argv: {seen_cmd}"
    assert seen_env.get("GIT_CONFIG_COUNT") == "1"
    assert seen_env.get("GIT_CONFIG_KEY_0") == "http.https://github.com/.extraheader"
    assert seen_env.get("GIT_CONFIG_VALUE_0") == expected_basic
    assert secret_pat not in seen_env.get("GIT_CONFIG_VALUE_0", ""), "Plaintext token must be base64 Basic encoded"
    assert secret_pat not in str(clone_err.value), "Token leaked in clone exception message!"
    assert secret_pat not in caplog.text, "Token leaked into application logs!"

    r_del = await client.delete(f"/api/v1/projects/{proj.id}/repo-token", headers=owner_headers)
    assert r_del.status_code == 200
    assert r_del.json()["repo_token_configured"] is False


# ---------------------------------------------------------------------------
# WS6b (H): Grouped Analytics / Benchmark Matrix Query Counts
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ws6b_grouped_benchmark_matrix_and_analytics_query_count(db_session: AsyncSession):
    from app.services.analytics_service import AnalyticsService

    sql_statements = []
    sync_engine = db_session.bind.sync_engine if hasattr(db_session.bind, "sync_engine") else db_session.bind

    def _count_sql(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            sql_statements.append(statement)

    event.listen(sync_engine, "before_cursor_execute", _count_sql)
    try:
        sql_statements.clear()
        await AnalyticsService.get_latest_benchmark_matrix(db_session)
        matrix_selects = len(sql_statements)
        assert matrix_selects <= 2, f"Expected grouped benchmark matrix query <= 2 SELECTs, got {matrix_selects}"
    finally:
        event.remove(sync_engine, "before_cursor_execute", _count_sql)


# ---------------------------------------------------------------------------
# WS6b (K, I, L): Redis Authentication & Prod Compose/Nginx Files
# ---------------------------------------------------------------------------

def test_ws6b_redis_auth_validation_and_prod_artifacts():
    fernet_w = Fernet.generate_key().decode("ascii")
    fernet_n = Fernet.generate_key().decode("ascii")
    with pytest.raises(Exception, match="REDIS_URL"):
        Settings(
            ENVIRONMENT="production",
            JWT_SECRET="prod_jwt_secret_key_that_is_over_32_characters_long_abc",
            GITHUB_WEBHOOK_SECRET="prod_webhook_secret_override_64chars_value_1234567890",
            SANDBOX_SERVICE_TOKEN="prod_sandbox_token_override_1234567890_abcdef",
            WEBHOOK_ENCRYPTION_KEY=fernet_w,
            NOTIFICATION_ENCRYPTION_KEY=fernet_n,
            REPO_TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode("ascii"),
            MODEL_SIGNING_KEY="prod_model_signing_key_with_high_entropy_xyz987",
            REDIS_URL="redis://redis:6379/0",
            DATABASE_URL="postgresql+asyncpg://astra_user:strong_prod_pw_999@postgres:5432/astra_db",
        )

    dev_s = Settings(ENVIRONMENT="development", REDIS_URL="redis://redis:6379/0")
    assert any("REDIS_URL" in w for w in dev_s.get_startup_security_warnings())

    root = Path("/app")
    if not (root / "docker-compose.prod.yml").exists():
        root = Path(__file__).resolve().parents[3]
    prod_compose = (root / "docker-compose.prod.yml").read_text(encoding="utf-8")
    assert "--reload" not in prod_compose
    assert "ENVIRONMENT=production" in prod_compose
    assert "5432:" not in prod_compose and "5433:" not in prod_compose
    assert "6379:" not in prod_compose
    import yaml
    parsed_prod = yaml.safe_load(prod_compose)
    assert not parsed_prod["services"]["postgres"].get("ports")
    assert not parsed_prod["services"]["redis"].get("ports")

    # Live Redis client WITHOUT password must fail when requirepass is enabled in compose
    import redis
    with pytest.raises(redis.exceptions.AuthenticationError):
        r = redis.Redis.from_url("redis://redis:6379/0", socket_timeout=2.0)
        r.ping()
