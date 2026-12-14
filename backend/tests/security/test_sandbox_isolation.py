"""Security tests for Phase 1 Task P1-2: Containerized Sandbox Isolation."""

import pytest

from engine.execution.sandbox_client import SandboxClient, SandboxResult


def test_sandbox_client_fallback_execution(monkeypatch):
    """Verify SandboxClient executes local fallback ONLY when ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION=1 in dev/test."""
    monkeypatch.setenv("ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION", "1")
    monkeypatch.setenv("ENVIRONMENT", "test")
    client = SandboxClient(runner_url="http://non-existent-sandbox-host:9999")
    res = client.execute(command=["python", "-c", "print('ASTRA_SANDBOX_OK')"])
    assert res.exit_code == 0
    assert "ASTRA_SANDBOX_OK" in res.stdout
    assert not res.timed_out
    assert not res.oom_killed


def test_sandbox_client_timeout_containment(monkeypatch):
    """Verify SandboxClient enforces timeout when command exceeds timeout limit under explicit unsafe fallback."""
    monkeypatch.setenv("ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION", "1")
    monkeypatch.setenv("ENVIRONMENT", "test")
    client = SandboxClient(runner_url="http://non-existent-sandbox-host:9999")
    res = client.execute(command=["python", "-c", "import time; time.sleep(10)"], timeout_seconds=2)
    assert res.exit_code == 124
    assert res.timed_out is True
    assert "TIMEOUT" in res.stderr


def test_sandbox_client_fails_closed_without_unsafe_flag(monkeypatch):
    """WS3a2 (2): SandboxClient must raise SandboxUnavailableError when runner is unreachable without unsafe flag."""
    from engine.execution.sandbox_client import SandboxUnavailableError
    monkeypatch.delenv("ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "development")
    client = SandboxClient(runner_url="http://non-existent-sandbox-host:9999")
    with pytest.raises(SandboxUnavailableError):
        client.execute(command=["python", "-c", "print('SHOULD_NOT_RUN')"])


def test_sandbox_client_unsafe_fallback_blocked_in_production(monkeypatch):
    """WS3a2 (2): Unsafe local fallback must NEVER run in production; must raise SandboxUnavailableError."""
    from engine.execution.sandbox_client import SandboxUnavailableError
    monkeypatch.setenv("ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION", "1")
    monkeypatch.setenv("ENVIRONMENT", "production")
    client = SandboxClient(runner_url="http://non-existent-sandbox-host:9999")
    with pytest.raises(SandboxUnavailableError):
        client.execute(command=["python", "-c", "print('SHOULD_NOT_RUN_PROD')"])


def test_sandbox_client_unsafe_fallback_scrubs_env_and_logs_warning(monkeypatch, caplog):
    """WS3a (3.1): Explicit unsafe fallback emits a loud WARNING and passes only allowlisted env vars."""
    import logging

    monkeypatch.setenv("ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION", "1")
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("JWT_SECRET", "top_secret_jwt_value_12345")
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret:pw@postgres/db")

    caplog.set_level(logging.WARNING)
    client = SandboxClient(runner_url="http://non-existent-sandbox-host:9999")
    res = client.execute(
        command=[
            "python",
            "-c",
            "import os; print(os.environ.get('JWT_SECRET', 'NONE'), os.environ.get('DATABASE_URL', 'NONE'), sorted(os.environ.keys()))",
        ]
    )
    assert res.exit_code == 0
    assert "top_secret_jwt_value_12345" not in res.stdout
    assert "postgresql://" not in res.stdout
    assert "NONE NONE" in res.stdout
    assert any("UNSAFE" in r.getMessage().upper() or "SANDBOX" in r.getMessage().upper() for r in caplog.records)


def test_sandbox_client_live_runner_execution():
    """Verify SandboxClient successfully communicates with live sandbox_runner service if reachable."""
    import httpx
    try:
        r = httpx.get("http://sandbox_runner:8001/health", timeout=2.0)
        if r.status_code != 200:
            pytest.skip("sandbox_runner service not reachable")
    except Exception:
        pytest.skip("sandbox_runner service not reachable")

    client = SandboxClient(runner_url="http://sandbox_runner:8001")
    res = client.execute(command=["python", "-c", "print('LIVE_SANDBOX_RUNNER_CONTAINER_OK')"])
    assert res.exit_code == 0
    assert "LIVE_SANDBOX_RUNNER_CONTAINER_OK" in res.stdout
    assert not res.timed_out
    assert not res.oom_killed


def test_sandbox_client_raises_request_error_on_4xx_and_unavailable_on_infra_error(monkeypatch):
    """WS3c (4): SandboxClient must raise SandboxRequestError on 4xx and SandboxUnavailableError on infrastructure_error=True."""
    import httpx
    from engine.execution.sandbox_client import SandboxRequestError, SandboxUnavailableError

    class _FakeResp:
        def __init__(self, status_code, payload_dict=None, text=""):
            self.status_code = status_code
            self._payload = payload_dict
            self.text = text

        def json(self):
            return self._payload

    class _FakeHttpxClient:
        def __init__(self, resp):
            self._resp = resp

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, *args, **kwargs):
            return self._resp

    monkeypatch.setattr(httpx, "Client", lambda **kw: _FakeHttpxClient(_FakeResp(400, text='{"detail":"bad image"}')))
    c = SandboxClient(runner_url="http://sandbox_runner:8001")
    with pytest.raises(SandboxRequestError):
        c.execute(command=["python", "-c", "print(1)"])

    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kw: _FakeHttpxClient(
            _FakeResp(
                200,
                payload_dict={
                    "exit_code": 1,
                    "stdout": "",
                    "stderr": "Sandbox runner error: Docker daemon timeout",
                    "duration_ms": 12.0,
                    "timed_out": False,
                    "oom_killed": False,
                    "infrastructure_error": True,
                },
            )
        ),
    )
    with pytest.raises(SandboxUnavailableError):
        c.execute(command=["python", "-c", "print(1)"])


# Raw Docker-SDK container egress/cgroups/pid tests moved to runner-backed tests
# in tests/security/test_sandbox_runtime.py (WS3b/WS3c).


@pytest.mark.asyncio
async def test_unit_test_outage_marks_run_failed_without_defects_or_clusters(
    client, db_session, admin_user, admin_headers, tmp_path, monkeypatch
):
    """WS3a2 (2): Sandbox outage must mark TestRun FAILED and create 0 TestResults, 0 defects, 0 clusters."""
    import uuid
    import os
    from sqlalchemy import select
    from app.models.domain import (
        Project, LanguageFramework, TestRun, TestRunStatus, TestResult, FailureAnalysisModel, DefectClusterModel
    )
    from app.api.v1 import code_editor as code_editor_api

    proj = Project(
        id=uuid.uuid4(),
        owner_id=admin_user.id,
        name=f"Outage Proj {uuid.uuid4().hex[:6]}",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        repository_url="https://github.com/example/outage-app",
    )
    db_session.add(proj)
    await db_session.commit()

    import shutil
    from pathlib import Path
    scratch_dir = Path(f"/app/scratch/{proj.id}")
    scratch_dir.mkdir(parents=True, exist_ok=True)
    (scratch_dir / "mod.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")

    monkeypatch.setenv("SANDBOX_RUNNER_URL", "http://non-existent-sandbox-host:9999")
    monkeypatch.delenv("ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION", raising=False)

    try:
        resp = await client.post(f"/api/v1/projects/{proj.id}/unit-tests/run", headers=admin_headers)
        assert resp.status_code == 503

        runs = (await db_session.execute(select(TestRun).where(TestRun.project_id == proj.id))).scalars().all()
        assert len(runs) == 1
        assert runs[0].status == TestRunStatus.FAILED
        assert "unavailable" in (runs[0].error_message or "").lower()
        assert runs[0].failed_tests == 0

        results = (await db_session.execute(select(TestResult).where(TestResult.test_run_id == runs[0].id))).scalars().all()
        defects = (await db_session.execute(select(FailureAnalysisModel).where(FailureAnalysisModel.project_id == proj.id))).scalars().all()
        clusters = (await db_session.execute(select(DefectClusterModel).where(DefectClusterModel.project_id == proj.id))).scalars().all()
        assert results == []
        assert defects == []
        assert clusters == []

        ed_resp = await client.post(f"/api/v1/projects/{proj.id}/code/run-tests", headers=admin_headers)
        assert ed_resp.status_code == 503
        assert "unavailable" in (ed_resp.json().get("detail") or "").lower()
    finally:
        if scratch_dir.exists():
            shutil.rmtree(scratch_dir, ignore_errors=True)


@pytest.mark.asyncio
async def test_conftest_blocks_direct_dev_database_session():
    """WS3a2 (5): conftest guard refuses direct dev DB access when non-test database is configured."""
    from app.db.session import async_session_factory
    with pytest.raises(RuntimeError, match="non-test database"):
        async with async_session_factory():
            pass
