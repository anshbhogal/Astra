"""WS8(4) failing-first & permanent tests: 3s connect timeout on all runner calls -> fast 503, and OperationalError -> 503 with request_id."""

import uuid
from types import SimpleNamespace

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError

from app.core.config import settings
from app.db.session import get_db
from app.main import create_app
from app.models.domain import LanguageFramework, Project
from app.services.sandbox_server_service import SandboxServerService
from engine.execution.sandbox_client import SandboxClient, SandboxUnavailableError


def test_sandbox_client_all_runner_calls_use_3s_connect_timeout(monkeypatch):
    """Every SandboxClient runner HTTP call must set connect=3.0 timeout and fail with SandboxUnavailableError."""
    recorded_timeouts = []

    class _TimeoutClient:
        def __init__(self, *args, **kwargs):
            recorded_timeouts.append(kwargs.get("timeout"))

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def post(self, *args, **kwargs):
            raise httpx.ConnectTimeout("simulated 3s connect timeout")

        def get(self, *args, **kwargs):
            raise httpx.ConnectTimeout("simulated 3s connect timeout")

    monkeypatch.setattr(httpx, "Client", _TimeoutClient)
    monkeypatch.delenv("ASTRA_ALLOW_UNSAFE_LOCAL_EXECUTION", raising=False)

    client = SandboxClient(runner_url="http://sandbox_runner:8001", service_token="test-token")

    calls = [
        ("execute", lambda: client.execute(["echo", "hi"], timeout_seconds=120)),
        ("start_mock_server", lambda: client.start_mock_server("proj-1", 20100)),
        ("get_mock_server_status", lambda: client.get_mock_server_status("proj-1")),
        ("stop_mock_server", lambda: client.stop_mock_server("proj-1")),
        ("cleanup_expired_servers", lambda: client.cleanup_expired_servers()),
        ("get_allocated_ports", lambda: client.get_allocated_ports()),
        ("cleanup_apr_scratch", lambda: client.cleanup_apr_scratch("job-123")),
    ]

    for name, fn in calls:
        recorded_timeouts.clear()
        with pytest.raises(SandboxUnavailableError, match=r".+"):
            fn()
        assert len(recorded_timeouts) == 1, f"{name} did not open httpx.Client"
        t = recorded_timeouts[0]
        assert isinstance(t, httpx.Timeout), f"{name} used {type(t).__name__} ({t}) instead of httpx.Timeout"
        assert t.connect == 3.0, f"{name} used connect={t.connect}, expected 3.0"


@pytest.mark.asyncio
async def test_sandbox_routes_return_fast_503_when_runner_unreachable(client, db_session, dev_user, dev_headers, monkeypatch):
    """When sandbox_runner times out or returns 5xx, all /sandbox/* routes fail fast with HTTP 503."""
    proj = Project(
        name="TimeoutTestProj",
        repository_url="https://github.com/example/timeout-test",
        default_branch="main",
        language_framework=LanguageFramework.PYTHON_FASTAPI,
        owner_id=dev_user.id,
    )
    db_session.add(proj)
    await db_session.commit()
    await db_session.refresh(proj)

    class _FailingTimeoutClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def post(self, *args, **kwargs):
            raise httpx.ConnectTimeout("connect timed out after 3s")

        def get(self, *args, **kwargs):
            raise httpx.ConnectTimeout("connect timed out after 3s")

    monkeypatch.setattr(httpx, "Client", _FailingTimeoutClient)
    old_client = SandboxServerService._client
    SandboxServerService._client = SandboxClient(runner_url="http://192.0.2.1:8001", service_token="tok")
    try:
        r_status = await client.get(f"/api/v1/projects/{proj.id}/sandbox/status", headers=dev_headers)
        assert r_status.status_code == 503, f"/sandbox/status returned {r_status.status_code}: {r_status.text}"

        r_stop = await client.post(f"/api/v1/projects/{proj.id}/sandbox/stop", headers=dev_headers)
        assert r_stop.status_code == 503, f"/sandbox/stop returned {r_stop.status_code}: {r_stop.text}"

        r_port = await client.get(f"/api/v1/projects/{proj.id}/sandbox/available-port", headers=dev_headers)
        assert r_port.status_code == 503, f"/sandbox/available-port returned {r_port.status_code}: {r_port.text}"

        r_start = await client.post(
            f"/api/v1/projects/{proj.id}/sandbox/start",
            json={"mode": "HYBRID"},
            headers=dev_headers,
        )
        assert r_start.status_code == 503, f"/sandbox/start returned {r_start.status_code}: {r_start.text}"
    finally:
        SandboxServerService._client = old_client


@pytest.mark.asyncio
async def test_database_operational_error_maps_to_503_with_request_id():
    """SQLAlchemy OperationalError must return HTTP 503 with request_id and without internal error details."""
    test_app = create_app(environment="test")

    class _FailingDB:
        async def execute(self, *args, **kwargs):
            raise OperationalError("SELECT 1", {}, Exception("connection to postgres timed out"))

    async def _override_get_db():
        yield _FailingDB()

    test_app.dependency_overrides[get_db] = _override_get_db

    # Hit an endpoint that queries DB immediately via get_db dependency (auth/login queries User table)
    allowed_origin = settings.CORS_ORIGINS[0] if settings.CORS_ORIGINS else "http://localhost:3000"
    transport = ASGITransport(app=test_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        resp = await ac.post(
            "/api/v1/auth/login",
            json={"email": "admin@astra.local", "password": "Secret123!"},
            headers={"Origin": allowed_origin},
        )

    assert resp.status_code == 503, f"Expected 503 on OperationalError, got {resp.status_code}: {resp.text}"
    body = resp.json()
    assert "request_id" in body and body["request_id"], f"Missing request_id in body: {body}"
    uuid.UUID(body["request_id"])  # valid UUID
    assert "connection to postgres timed out" not in resp.text
    assert resp.headers.get("access-control-allow-origin") == allowed_origin
