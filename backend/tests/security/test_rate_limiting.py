"""Security tests for Phase 1 Task P1-4: API Rate Limiting."""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rate_limit import limiter
from app.models.domain import User, UserRole
from app.core.security import get_password_hash


@pytest.mark.asyncio
async def test_login_rate_limiting_blocks_after_5_attempts(
    client: AsyncClient,
    db_session: AsyncSession
):
    """The 6th login attempt within one minute must trigger HTTP 429 Too Many Requests."""
    prev_enabled = limiter.enabled
    limiter.enabled = True
    limiter.reset()

    try:
        # Create approved user
        user = User(
            email="ratelimit_user@example.com",
            hashed_password=get_password_hash("ValidPass123!"),
            full_name="Rate Limit Target",
            role=UserRole.DEVELOPER,
            is_active=True,
            is_approved=True,
            token_version=1
        )
        db_session.add(user)
        await db_session.commit()

        login_payload = {
            "email": "ratelimit_user@example.com",
            "password": "WrongPassword123!"
        }

        # First 5 login attempts should return 401 (Unauthorized)
        for i in range(5):
            resp = await client.post("/api/v1/auth/login", json=login_payload)
            assert resp.status_code == 401, f"Attempt {i+1} expected 401, got {resp.status_code}: {resp.text}"

        # 6th attempt must be rejected with 429 Too Many Requests
        blocked_resp = await client.post("/api/v1/auth/login", json=login_payload)
        assert blocked_resp.status_code == 429, f"Expected 429, got {blocked_resp.status_code}: {blocked_resp.text}"
        assert "rate limit exceeded" in blocked_resp.text.lower() or "too many requests" in blocked_resp.text.lower()
    finally:
        limiter.reset()
        limiter.enabled = prev_enabled


@pytest.mark.asyncio
async def test_register_and_refresh_rate_limiting_and_malformed_bearer(client: AsyncClient):
    """POST /auth/register (5/min) and POST /auth/refresh (30/min) enforce real slowapi limits without crashing on bad headers."""
    from starlette.requests import Request
    from app.core.rate_limit import get_rate_limit_key

    # Malformed Authorization header must not raise in key function
    for bad_auth in [b"Bearer ", b"Bearer not.a.valid.jwt", b"Basic abc", b""]:
        req = Request({"type": "http", "method": "GET", "path": "/", "headers": [(b"authorization", bad_auth)]})
        key = get_rate_limit_key(req)
        assert isinstance(key, str) and len(key) > 0

    prev_enabled = limiter.enabled
    limiter.enabled = True
    limiter.reset()
    try:
        # /auth/register limited at 5/minute
        for i in range(5):
            r = await client.post(
                "/api/v1/auth/register",
                json={"email": f"rl_reg_{i}@example.com", "password": "ValidPassword123!", "full_name": "RL Reg"},
            )
            assert r.status_code in (201, 400, 422), f"Unexpected {r.status_code}"
        r6 = await client.post(
            "/api/v1/auth/register",
            json={"email": "rl_reg_6@example.com", "password": "ValidPassword123!", "full_name": "RL Reg"},
        )
        assert r6.status_code == 429

        limiter.reset()
        # /auth/refresh limited at 30/minute
        for i in range(30):
            r = await client.post("/api/v1/auth/refresh", json={"refresh_token": f"bad_{i}"})
            assert r.status_code in (401, 503), f"Unexpected {r.status_code}"
        r31 = await client.post("/api/v1/auth/refresh", json={"refresh_token": "bad_31"})
        assert r31.status_code == 429
    finally:
        limiter.reset()
        limiter.enabled = prev_enabled


@pytest.mark.asyncio
async def test_proxy_headers_trusted_vs_untrusted_peer_rate_limiting(db_session: AsyncSession):
    """Untrusted peer X-Forwarded-For is ignored; trusted nginx peer X-Forwarded-For is used for rate-limit key."""
    from httpx import ASGITransport, AsyncClient
    from pydantic import ValidationError
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
    from app.core.config import Settings, settings
    from app.db.session import get_db
    from app.main import app

    assert hasattr(settings, "TRUSTED_PROXY_IPS")
    assert "*" not in settings.TRUSTED_PROXY_IPS
    with pytest.raises(ValidationError):
        Settings(TRUSTED_PROXY_IPS="*")

    async def _override_get_db():
        yield db_session

    prev_get_db_override = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = _override_get_db
    proxy_app = ProxyHeadersMiddleware(app, trusted_hosts=settings.TRUSTED_PROXY_IPS)

    def _peer_wrapped(peer_ip: str):
        async def _asgi(scope, receive, send):
            scope = dict(scope)
            scope["client"] = (peer_ip, 54321)
            await proxy_app(scope, receive, send)
        return _asgi

    prev_enabled = limiter.enabled
    limiter.enabled = True
    limiter.reset()
    try:
        login_payload = {"email": "proxy_rl_user@example.com", "password": "WrongPassword123!"}

        # 1. Untrusted peer tries spoofing different X-Forwarded-For values -> ignored; 6th hits 429
        async with AsyncClient(transport=ASGITransport(app=_peer_wrapped("203.0.113.50")), base_url="http://test") as c_untrusted:
            for i in range(5):
                r = await c_untrusted.post(
                    "/api/v1/auth/login",
                    json=login_payload,
                    headers={"X-Forwarded-For": f"198.51.100.{i + 1}"},
                )
                assert r.status_code == 401
            r6 = await c_untrusted.post(
                "/api/v1/auth/login",
                json=login_payload,
                headers={"X-Forwarded-For": "198.51.100.99"},
            )
            assert r6.status_code == 429

        limiter.reset()
        # 2. Trusted nginx peer (172.28.0.10) forwards distinct client IPs -> separate buckets
        async with AsyncClient(transport=ASGITransport(app=_peer_wrapped("172.28.0.10")), base_url="http://test") as c_trusted:
            for _ in range(5):
                r = await c_trusted.post(
                    "/api/v1/auth/login",
                    json=login_payload,
                    headers={"X-Forwarded-For": "198.51.100.10"},
                )
                assert r.status_code == 401
            r_blocked = await c_trusted.post(
                "/api/v1/auth/login",
                json=login_payload,
                headers={"X-Forwarded-For": "198.51.100.10"},
            )
            assert r_blocked.status_code == 429

            # Second end-client behind same trusted proxy still has its own quota
            r_other_client = await c_trusted.post(
                "/api/v1/auth/login",
                json=login_payload,
                headers={"X-Forwarded-For": "198.51.100.11"},
            )
            assert r_other_client.status_code == 401
    finally:
        limiter.reset()
        limiter.enabled = prev_enabled
        if prev_get_db_override is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = prev_get_db_override
