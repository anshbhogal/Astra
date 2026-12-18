"""WS6c Celery Role Split, Single Beat Scheduler, Atomic Task Idempotency, Narrow Circuit Breaker & Private Repo Auth."""

import asyncio
import base64
import functools
import http.server
import logging
import socketserver
import subprocess
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import kombu.exceptions
import pytest
import redis.exceptions
import yaml
from cryptography.fernet import Fernet
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.security import create_access_token, get_password_hash
from app.models.domain import (
    AnalysisStage,
    AnalysisStatus,
    GenerationJob,
    GenerationJobStatus,
    LanguageFramework,
    Project,
    ProjectAnalysis,
    TestRun,
    TestRunStatus,
    TestSuite,
    User,
    UserRole,
    WebhookEventModel,
)


def _repo_file(rel: str) -> Path:
    for base in (Path("/etc/astra"), Path("/app"), Path(__file__).resolve().parents[3]):
        cand = base / rel
        if cand.exists():
            return cand
        cand_name = base / Path(rel).name
        if base == Path("/etc/astra") and cand_name.exists():
            return cand_name
    return Path(__file__).resolve().parents[3] / rel


# ---------------------------------------------------------------------------
# WS6c (1): Split Celery config by process role
# ---------------------------------------------------------------------------

def test_ws6c_celery_config_split_by_process_role():
    from app.core.celery_app import configure_celery_for_role

    client_cfg = configure_celery_for_role("client")
    assert client_cfg["task_publish_retry"] is False
    assert client_cfg["broker_connection_retry"] is False
    assert client_cfg["broker_connection_max_retries"] == 0

    worker_cfg = configure_celery_for_role("worker")
    assert worker_cfg["broker_connection_retry"] is True
    assert worker_cfg["broker_connection_retry_on_startup"] is True
    assert worker_cfg["broker_connection_max_retries"] is None


# ---------------------------------------------------------------------------
# WS6c (2): Dedicated single celery_beat service & reaper grace period
# ---------------------------------------------------------------------------

def test_ws6c_compose_single_celery_beat_and_reaper_grace():
    from app.tasks.reaper import (
        DEFAULT_STUCK_JOB_AGE_SECONDS,
        STUCK_JOB_GRACE_SECONDS,
        TASK_TIME_LIMIT_SECONDS,
    )

    assert TASK_TIME_LIMIT_SECONDS == 900
    assert STUCK_JOB_GRACE_SECONDS == 60
    assert DEFAULT_STUCK_JOB_AGE_SECONDS == TASK_TIME_LIMIT_SECONDS + STUCK_JOB_GRACE_SECONDS == 960

    dev_compose = yaml.safe_load(_repo_file("docker-compose.yml").read_text(encoding="utf-8"))
    prod_compose = yaml.safe_load(_repo_file("docker-compose.prod.yml").read_text(encoding="utf-8"))

    assert "celery_beat" in dev_compose["services"]
    assert "celery_beat" in prod_compose["services"]
    dev_worker_cmd = " ".join(dev_compose["services"]["celery_worker"]["command"]) if isinstance(dev_compose["services"]["celery_worker"]["command"], list) else str(dev_compose["services"]["celery_worker"]["command"])
    prod_worker_cmd = " ".join(prod_compose["services"]["celery_worker"]["command"]) if isinstance(prod_compose["services"]["celery_worker"]["command"], list) else str(prod_compose["services"]["celery_worker"]["command"])
    assert " -B" not in f" {dev_worker_cmd}" and "--beat" not in dev_worker_cmd
    assert " -B" not in f" {prod_worker_cmd}" and "--beat" not in prod_worker_cmd


# ---------------------------------------------------------------------------
# WS6c (3): Atomic task-start idempotency & worker-lost handling
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ws6c_atomic_task_start_idempotency_and_worker_lost(db_session: AsyncSession, caplog):
    from app.tasks.analyzer_tasks import execute_analysis_pipeline
    from app.tasks.execution_tasks import execute_test_run_pipeline
    from app.tasks.generation_tasks import execute_generation_job_pipeline
    from app.services.cicd_service import CICDService

    caplog.set_level(logging.INFO)
    TestLocal = async_sessionmaker(bind=db_session.bind, class_=AsyncSession, expire_on_commit=False)

    uid = uuid.uuid4()
    user = User(
        id=uid,
        email=f"idem6c_{uid.hex[:8]}@example.com",
        hashed_password=get_password_hash("StrongPassword!123"),
        full_name="Idem 6c",
        role=UserRole.ADMIN,
        is_active=True,
        is_approved=True,
    )
    proj = Project(
        id=uuid.uuid4(),
        name="Atomic Claim Proj",
        repository_url="https://github.com/acme/atomic.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=uid,
    )
    suite = TestSuite(project_id=proj.id, name="S", total_cases=0, version="1.0.0")
    db_session.add_all([user, proj, suite])
    await db_session.flush()

    # 1. Job already marked FAILED by dispatch timeout must NEVER run
    failed_analysis = ProjectAnalysis(
        project_id=proj.id,
        repository_url=proj.repository_url,
        branch="main",
        status=AnalysisStatus.FAILED,
        current_stage=AnalysisStage.CLONING,
        error_message="queue unavailable: timed out",
    )
    # 2. Job already RUNNING when redelivered must be marked FAILED ("worker lost") and not re-run
    running_analysis = ProjectAnalysis(
        project_id=proj.id,
        repository_url=proj.repository_url,
        branch="main",
        status=AnalysisStatus.RUNNING,
        current_stage=AnalysisStage.CLONING,
        started_at=datetime.now(timezone.utc),
    )
    running_run = TestRun(
        project_id=proj.id,
        suite_id=suite.id,
        status=TestRunStatus.RUNNING,
        started_at=datetime.now(timezone.utc),
    )
    running_gen = GenerationJob(
        project_id=proj.id,
        status=GenerationJobStatus.RUNNING,
        configuration={},
        configuration_hash="0" * 64,
    )
    running_wh = WebhookEventModel(
        project_id=proj.id,
        provider="GITHUB",
        delivery_id=f"deliv-{uuid.uuid4().hex[:8]}",
        event_type="push",
        signature_verified=True,
        payload_redacted={},
        processing_status="PROCESSING",
    )
    db_session.add_all([failed_analysis, running_analysis, running_run, running_gen, running_wh])
    await db_session.commit()

    class _FakeEng:
        async def dispose(self):
            return None

    with patch("app.tasks.analyzer_tasks.create_async_engine", return_value=_FakeEng()):
        with patch("app.tasks.analyzer_tasks.async_sessionmaker", return_value=TestLocal):
            with patch("app.tasks.analyzer_tasks.GitRepoCloner") as mock_cloner:
                await execute_analysis_pipeline(str(failed_analysis.id))
                await execute_analysis_pipeline(str(running_analysis.id))
                assert mock_cloner.call_count == 0

    with patch("app.tasks.execution_tasks.HealthChecker") as mock_hc:
        await execute_test_run_pipeline(str(running_run.id), session_factory=TestLocal)
        assert mock_hc.call_count == 0

    with patch("app.tasks.generation_tasks.create_async_engine", return_value=_FakeEng()):
        with patch("app.tasks.generation_tasks.async_sessionmaker", return_value=TestLocal):
            with patch("app.tasks.generation_tasks.AdvancedTestSuiteGenerator") as mock_gen:
                await execute_generation_job_pipeline(str(running_gen.id))
                assert mock_gen.call_count == 0

    cicd_res = await CICDService(db_session).process_webhook_event(running_wh.id)
    assert "worker lost" in str(cicd_res).lower() or running_wh.processing_status == "FAILED"

    await db_session.refresh(failed_analysis)
    await db_session.refresh(running_analysis)
    await db_session.refresh(running_run)
    await db_session.refresh(running_gen)
    await db_session.refresh(running_wh)

    assert failed_analysis.status == AnalysisStatus.FAILED
    assert running_analysis.status == AnalysisStatus.FAILED
    assert "worker lost" in (running_analysis.error_message or "").lower()
    assert running_run.status == TestRunStatus.FAILED
    assert "worker lost" in (running_run.error_message or "").lower()
    assert running_gen.status == GenerationJobStatus.FAILED
    assert "worker lost" in (running_gen.error_message or "").lower()
    assert running_wh.processing_status == "FAILED"

    # 3. Same QUEUED job delivered twice: first runs, second is a no-op
    queued_gen = GenerationJob(
        project_id=proj.id,
        status=GenerationJobStatus.PENDING,
        configuration={},
        configuration_hash="1" * 64,
    )
    db_session.add(queued_gen)
    await db_session.commit()
    with patch("app.tasks.generation_tasks.create_async_engine", return_value=_FakeEng()):
        with patch("app.tasks.generation_tasks.async_sessionmaker", return_value=TestLocal):
            await execute_generation_job_pipeline(str(queued_gen.id))
            # Second delivery must skip without re-running or changing FAILED status
            with patch("app.tasks.generation_tasks.AdvancedTestSuiteGenerator") as mock_gen2:
                await execute_generation_job_pipeline(str(queued_gen.id))
                assert mock_gen2.call_count == 0


# ---------------------------------------------------------------------------
# WS6c (4): Narrow circuit breaker & 503 vs 500 with request_id
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ws6c_only_transient_broker_errors_trip_circuit_and_return_503(
    client: AsyncClient, db_session: AsyncSession
):
    import app.core.security as security_mod
    from app.core.celery_dispatch import dispatch_task

    uid = uuid.uuid4()
    admin = User(
        id=uid,
        email=f"cb6c_{uid.hex[:8]}@example.com",
        hashed_password=get_password_hash("StrongPassword!123"),
        full_name="CB6c Admin",
        role=UserRole.ADMIN,
        is_active=True,
        is_approved=True,
    )
    proj = Project(
        id=uuid.uuid4(),
        name="CB6c Proj",
        repository_url="https://github.com/acme/cb6c.git",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=uid,
    )
    db_session.add_all([admin, proj])
    await db_session.commit()
    headers = {"Authorization": f"Bearer {create_access_token(subject=admin.id, token_version=admin.token_version)}"}

    # A. Non-connection exception MUST NOT trip circuit breaker and MUST propagate as 500 with request_id
    security_mod._redis_circuit_open_until = 0.0
    bad_task = MagicMock()
    bad_task.delay.side_effect = ValueError("non-transient serialization bug")
    with pytest.raises(ValueError, match="serialization bug"):
        await dispatch_task(bad_task, "arg1", db=db_session)
    assert security_mod._redis_circuit_open_until == 0.0

    from httpx import ASGITransport
    from app.main import app

    with patch("app.api.v1.ml.train_prioritization_model_task") as mock_ml_task:
        mock_ml_task.delay.side_effect = ValueError("bad payload arg")
        async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as err_client:
            r500 = await err_client.post(
                f"/api/v1/projects/{proj.id}/ml/train",
                headers=headers,
            )
    assert r500.status_code == 500, r500.text
    assert "request_id" in r500.json()
    assert security_mod._redis_circuit_open_until == 0.0

    # B. Transient kombu OperationalError trips circuit breaker and returns 503 queue unavailable
    kombu_task = MagicMock()
    kombu_task.delay.side_effect = kombu.exceptions.OperationalError("broker down")
    with pytest.raises(HTTPException) as exc503:
        await dispatch_task(kombu_task, "arg1", db=db_session)
    assert exc503.value.status_code == 503
    assert "queue unavailable" in exc503.value.detail.lower()
    assert security_mod._redis_circuit_open_until > 0.0


# ---------------------------------------------------------------------------
# WS6c (5): Per-host Basic auth headers, real HTTP git server clone & REPO_TOKEN_ENCRYPTION_KEY
# ---------------------------------------------------------------------------

def test_ws6c_repo_token_key_validator_and_provider_basic_auth_headers():
    from engine.analyzer.repo_cloner import build_git_basic_auth_header

    fernet_w = Fernet.generate_key().decode("ascii")
    fernet_n = Fernet.generate_key().decode("ascii")
    with pytest.raises(Exception, match="REPO_TOKEN_ENCRYPTION_KEY"):
        Settings(
            ENVIRONMENT="production",
            JWT_SECRET="prod_jwt_secret_key_that_is_over_32_characters_long_abc",
            GITHUB_WEBHOOK_SECRET="prod_webhook_secret_override_64chars_value_1234567890",
            SANDBOX_SERVICE_TOKEN="prod_sandbox_token_override_1234567890_abcdef",
            WEBHOOK_ENCRYPTION_KEY=fernet_w,
            NOTIFICATION_ENCRYPTION_KEY=fernet_n,
            REPO_TOKEN_ENCRYPTION_KEY=None,
            MODEL_SIGNING_KEY="prod_model_signing_key_with_high_entropy_xyz987",
            REDIS_URL="redis://:StrongRedisPass99@redis:6379/0",
            DATABASE_URL="postgresql+asyncpg://astra_user:strong_prod_pw_999@postgres:5432/astra_db",
            CORS_ORIGINS=["https://app.astra.example.com"],
        )

    dev_s = Settings(ENVIRONMENT="development", REPO_TOKEN_ENCRYPTION_KEY=None)
    assert any("REPO_TOKEN_ENCRYPTION_KEY" in w for w in dev_s.get_startup_security_warnings())

    tok = "tok_secret_value_123"
    assert build_git_basic_auth_header("github.com", tok) == (
        "Authorization: Basic " + base64.b64encode(f"x-access-token:{tok}".encode()).decode("ascii")
    )
    assert build_git_basic_auth_header("bitbucket.org", tok) == (
        "Authorization: Basic " + base64.b64encode(f"x-token-auth:{tok}".encode()).decode("ascii")
    )
    assert build_git_basic_auth_header("gitlab.com", tok) == (
        "Authorization: Basic " + base64.b64encode(f"oauth2:{tok}".encode()).decode("ascii")
    )


def test_ws6c_private_repo_local_http_basic_auth_clone_and_redaction(tmp_path, caplog):
    from engine.analyzer.repo_cloner import GitRepoCloner

    caplog.set_level(logging.DEBUG)
    work = tmp_path / "src_repo"
    bare = tmp_path / "srv" / "private.git"
    work.mkdir()
    bare.parent.mkdir()

    subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "Tester"], check=True)
    (work / "hello.py").write_text("def greet():\n    return 'private-ok'\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "clone", "--bare", str(work), str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "--git-dir", str(bare), "update-server-info"], check=True)

    valid_token = "ghp_ValidBasicAuthSecret987654321"
    expected_b64 = base64.b64encode(f"x-access-token:{valid_token}".encode("utf-8")).decode("ascii")
    expected_header = f"Basic {expected_b64}"

    git_exec = Path(subprocess.check_output(["git", "--exec-path"], text=True).strip())
    http_backend = git_exec / "git-http-backend"
    assert http_backend.exists()

    class _AuthHandler(http.server.BaseHTTPRequestHandler):
        def _handle_git(self):
            import os as _os
            from urllib.parse import urlsplit

            if self.headers.get("Authorization") != expected_header:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="ASTRA-Git"')
                self.end_headers()
                return

            split = urlsplit(self.path)
            content_len = int(self.headers.get("Content-Length") or 0)
            req_body = self.rfile.read(content_len) if content_len > 0 else b""
            cgi_env = {
                "PATH": _os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                "REQUEST_METHOD": self.command,
                "GIT_PROJECT_ROOT": str(bare.parent),
                "GIT_HTTP_EXPORT_ALL": "1",
                "PATH_INFO": split.path,
                "QUERY_STRING": split.query,
                "REMOTE_USER": "x-access-token",
                "REMOTE_ADDR": "127.0.0.1",
            }
            if self.headers.get("Content-Type"):
                cgi_env["CONTENT_TYPE"] = self.headers["Content-Type"]
            if content_len > 0:
                cgi_env["CONTENT_LENGTH"] = str(content_len)

            out = subprocess.run([str(http_backend)], input=req_body, env=cgi_env, capture_output=True)
            sep = b"\r\n\r\n" if b"\r\n\r\n" in out.stdout else b"\n\n"
            raw_hdrs, resp_body = out.stdout.split(sep, 1)
            status_code = 200
            hdr_pairs = []
            for hline in raw_hdrs.decode("latin1").splitlines():
                if ":" in hline:
                    k, v = hline.split(":", 1)
                    if k.lower() == "status":
                        status_code = int(v.strip().split()[0])
                    else:
                        hdr_pairs.append((k.strip(), v.strip()))
            self.send_response(status_code)
            for k, v in hdr_pairs:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

        def do_GET(self):
            self._handle_git()

        def do_POST(self):
            self._handle_git()

        def log_message(self, format, *args):
            return

    class _ThreadedTCP(socketserver.ThreadingMixIn, http.server.HTTPServer):
        allow_reuse_address = True

    srv = _ThreadedTCP(("127.0.0.1", 0), _AuthHandler)
    port = srv.server_address[1]
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()
    try:
        repo_url = f"http://127.0.0.1:{port}/private.git"
        cloner = GitRepoCloner(allow_local_test_repo=True)

        # Wrong token fails
        with pytest.raises(RuntimeError) as bad_err:
            cloner.clone(repo_url, tmp_path / "dest_bad", branch="main", access_token="wrong_token_000")
        assert "wrong_token_000" not in str(bad_err.value)

        # Valid token succeeds via GIT_CONFIG_* env-only Basic auth; check argv & /proc/<pid>/cmdline
        seen_cmds = []
        seen_proc_cmdlines = []
        orig_popen = subprocess.Popen

        def _spy_popen(cmd, **kwargs):
            seen_cmds.append(list(cmd))
            proc = orig_popen(cmd, **kwargs)
            proc_cmdline_path = Path(f"/proc/{proc.pid}/cmdline")
            if proc_cmdline_path.exists():
                try:
                    seen_proc_cmdlines.append(proc_cmdline_path.read_bytes().decode("utf-8", errors="replace"))
                except Exception:
                    pass
            return proc

        with patch("engine.analyzer.repo_cloner.subprocess.Popen", side_effect=_spy_popen):
            res = cloner.clone(repo_url, tmp_path / "dest_ok", branch="main", access_token=valid_token)
        assert (Path(res.repository_path) / "hello.py").is_file()
        assert all(valid_token not in arg and expected_b64 not in arg for cmd in seen_cmds for arg in cmd)
        assert all(valid_token not in cl and expected_b64 not in cl for cl in seen_proc_cmdlines)
        assert valid_token not in caplog.text and expected_b64 not in caplog.text
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# WS6c (6) & (7): Production CSP, CORS localhost rejection, ruff.toml & gitignore
# ---------------------------------------------------------------------------

def test_ws6c_prod_csp_cors_localhost_rejected_and_repo_hygiene():
    fernet_w = Fernet.generate_key().decode("ascii")
    fernet_n = Fernet.generate_key().decode("ascii")
    fernet_r = Fernet.generate_key().decode("ascii")

    with pytest.raises(Exception, match="CORS_ORIGINS"):
        Settings(
            ENVIRONMENT="production",
            JWT_SECRET="prod_jwt_secret_key_that_is_over_32_characters_long_abc",
            GITHUB_WEBHOOK_SECRET="prod_webhook_secret_override_64chars_value_1234567890",
            SANDBOX_SERVICE_TOKEN="prod_sandbox_token_override_1234567890_abcdef",
            WEBHOOK_ENCRYPTION_KEY=fernet_w,
            NOTIFICATION_ENCRYPTION_KEY=fernet_n,
            REPO_TOKEN_ENCRYPTION_KEY=fernet_r,
            MODEL_SIGNING_KEY="prod_model_signing_key_with_high_entropy_xyz987",
            REDIS_URL="redis://:StrongRedisPass99@redis:6379/0",
            DATABASE_URL="postgresql+asyncpg://astra_user:strong_prod_pw_999@postgres:5432/astra_db",
            CORS_ORIGINS=["http://localhost:3000"],
        )

    prod_nginx = _repo_file("frontend/nginx.prod.conf").read_text(encoding="utf-8")
    assert "localhost" not in prod_nginx
    assert " ws:" not in prod_nginx and " wss:;" not in prod_nginx
    assert "wss://$http_host" in prod_nginx or "wss://$host" in prod_nginx
    assert "fonts.googleapis.com" not in prod_nginx and "fonts.gstatic.com" not in prod_nginx

    gitignore_txt = _repo_file(".gitignore").read_text(encoding="utf-8")
    assert "backend/benchmark_apps/" in gitignore_txt
    assert "backend/docker-compose.yml" in gitignore_txt

    ruff_path = _repo_file("ruff.toml")
    assert ruff_path.is_file()
    ruff_txt = ruff_path.read_text(encoding="utf-8")
    assert '"S"' in ruff_txt and '"B"' in ruff_txt
    assert "E712" in ruff_txt and "per-file-ignores" in ruff_txt
