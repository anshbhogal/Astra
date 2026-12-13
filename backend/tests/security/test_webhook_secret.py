"""Security tests for Phase 0 Task P0-5: Webhook HMAC Secret and Validation."""

import hashlib
import hmac
import json
import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings


@pytest.mark.asyncio
async def test_webhook_old_default_secret_rejected(client: AsyncClient):
    """A webhook signed with the old hardcoded default secret must be rejected with 403 Forbidden."""
    payload = {
        "action": "push",
        "repository": {"full_name": "example/test-repo", "clone_url": "https://github.com/example/test-repo.git"}
    }
    raw_body = json.dumps(payload).encode("utf-8")

    # Old vulnerable default secret from audit
    old_secret = "astra_webhook_secret_key_2026"
    old_signature = "sha256=" + hmac.new(old_secret.encode("utf-8"), msg=raw_body, digestmod=hashlib.sha256).hexdigest()

    headers = {
        "X-GitHub-Event": "push",
        "X-GitHub-Delivery": "test-delivery-old-secret",
        "X-Hub-Signature-256": old_signature,
        "Content-Type": "application/json"
    }

    resp = await client.post("/api/v1/webhooks/github", content=raw_body, headers=headers)
    assert resp.status_code == 403, (
        f"Expected 403 Forbidden for webhook signed with old default secret, got {resp.status_code}: {resp.text}"
    )


@pytest.mark.asyncio
async def test_webhook_valid_secret_accepted(client: AsyncClient):
    """A webhook signed with the configured settings.GITHUB_WEBHOOK_SECRET must be accepted with 202."""
    payload = {
        "action": "push",
        "repository": {"full_name": "example/test-repo", "clone_url": "https://github.com/example/test-repo.git"}
    }
    raw_body = json.dumps(payload).encode("utf-8")

    current_secret = getattr(settings, "GITHUB_WEBHOOK_SECRET", None)
    assert current_secret is not None and current_secret != "astra_webhook_secret_key_2026", (
        "GITHUB_WEBHOOK_SECRET must be set and must not equal the old default secret"
    )

    valid_signature = "sha256=" + hmac.new(current_secret.encode("utf-8"), msg=raw_body, digestmod=hashlib.sha256).hexdigest()

    headers = {
        "X-GitHub-Event": "push",
        "X-GitHub-Delivery": "test-delivery-valid-secret",
        "X-Hub-Signature-256": valid_signature,
        "Content-Type": "application/json"
    }

    resp = await client.post("/api/v1/webhooks/github", content=raw_body, headers=headers)
    assert resp.status_code == 202, (
        f"Expected 202 Accepted for valid webhook signature, got {resp.status_code}: {resp.text}"
    )


@pytest.mark.asyncio
async def test_webhook_requires_delivery_header_and_dedupes_body_hash(client: AsyncClient):
    """/webhooks/github must return 400 without X-GitHub-Delivery and dedupe identical bodies across delivery IDs (Redis + LRU fallback)."""
    import uuid
    from unittest.mock import patch

    payload = {
        "action": "push",
        "repository": {"full_name": "example/replay-repo", "clone_url": "https://github.com/example/replay-repo.git"},
        "ref": "refs/heads/main",
        "nonce": uuid.uuid4().hex,
    }
    raw_body = json.dumps(payload).encode("utf-8")
    sig = "sha256=" + hmac.new(settings.GITHUB_WEBHOOK_SECRET.encode("utf-8"), msg=raw_body, digestmod=hashlib.sha256).hexdigest()

    # 1. Missing X-GitHub-Delivery must return 400
    r_missing = await client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": sig, "Content-Type": "application/json"},
    )
    assert r_missing.status_code == 400

    # 2. Same body with fresh X-GitHub-Delivery must be deduped
    r1 = await client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": "deliv-hash-1", "X-Hub-Signature-256": sig, "Content-Type": "application/json"},
    )
    assert r1.status_code == 202
    assert r1.json()["status"] == "ACCEPTED"

    r2 = await client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": "deliv-hash-2", "X-Hub-Signature-256": sig, "Content-Type": "application/json"},
    )
    assert r2.status_code == 202
    assert r2.json()["status"] == "DUPLICATE_IGNORED"

    # 3. Redis down -> falls back to in-process LRU for body-hash dedupe
    payload2 = {
        "action": "push",
        "repository": {"full_name": "example/lru-repo", "clone_url": "https://github.com/example/lru-repo.git"},
        "nonce": uuid.uuid4().hex,
    }
    raw_body2 = json.dumps(payload2).encode("utf-8")
    sig2 = "sha256=" + hmac.new(settings.GITHUB_WEBHOOK_SECRET.encode("utf-8"), msg=raw_body2, digestmod=hashlib.sha256).hexdigest()
    with patch("app.core.security.get_redis_client", return_value=None):
        r_lru1 = await client.post(
            "/api/v1/webhooks/github",
            content=raw_body2,
            headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": "lru-deliv-1", "X-Hub-Signature-256": sig2, "Content-Type": "application/json"},
        )
        assert r_lru1.status_code == 202
        assert r_lru1.json()["status"] == "ACCEPTED"

        r_lru2 = await client.post(
            "/api/v1/webhooks/github",
            content=raw_body2,
            headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": "lru-deliv-2", "X-Hub-Signature-256": sig2, "Content-Type": "application/json"},
        )
        assert r_lru2.status_code == 202
        assert r_lru2.json()["status"] == "DUPLICATE_IGNORED"


@pytest.mark.asyncio
async def test_webhook_failed_processing_does_not_poison_retry(client: AsyncClient):
    """If the first /webhooks/github delivery fails before commit, retrying the exact same body must succeed."""
    import uuid
    from unittest.mock import patch
    from sqlalchemy.ext.asyncio import AsyncSession

    payload = {
        "action": "push",
        "repository": {"full_name": "example/retry-repo", "clone_url": "https://github.com/example/retry-repo.git"},
        "nonce": uuid.uuid4().hex,
    }
    raw_body = json.dumps(payload).encode("utf-8")
    sig = "sha256=" + hmac.new(settings.GITHUB_WEBHOOK_SECRET.encode("utf-8"), msg=raw_body, digestmod=hashlib.sha256).hexdigest()

    real_commit = AsyncSession.commit
    fail_once = True

    async def flaky_commit(self):
        nonlocal fail_once
        if fail_once:
            fail_once = False
            raise RuntimeError("Simulated DB commit failure")
        return await real_commit(self)

    with patch.object(AsyncSession, "commit", flaky_commit):
        with pytest.raises(RuntimeError, match="Simulated DB commit failure"):
            await client.post(
                "/api/v1/webhooks/github",
                content=raw_body,
                headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": f"retry-1-{uuid.uuid4().hex}", "X-Hub-Signature-256": sig, "Content-Type": "application/json"},
            )

    # Retry with exact same raw body must be processed, NOT dropped as DUPLICATE_IGNORED
    r_retry = await client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": f"retry-2-{uuid.uuid4().hex}", "X-Hub-Signature-256": sig, "Content-Type": "application/json"},
    )
    assert r_retry.status_code == 202
    assert r_retry.json()["status"] == "ACCEPTED"

    # Subsequent replay after success IS ignored
    r_dup = await client.post(
        "/api/v1/webhooks/github",
        content=raw_body,
        headers={"X-GitHub-Event": "push", "X-GitHub-Delivery": f"retry-3-{uuid.uuid4().hex}", "X-Hub-Signature-256": sig, "Content-Type": "application/json"},
    )
    assert r_dup.status_code == 202
    assert r_dup.json()["status"] == "DUPLICATE_IGNORED"


@pytest.mark.asyncio
async def test_webhook_delivery_id_integrity_error_returns_duplicate_ignored(
    client: AsyncClient, db_session: AsyncSession
):
    """TTL must be 86400s and a unique-constraint IntegrityError on delivery_id insert must return DUPLICATE_IGNORED."""
    import uuid
    from unittest.mock import patch
    from sqlalchemy.ext.asyncio import AsyncSession as _AsyncSession
    from app.core.webhook_dedupe import WEBHOOK_BODY_DEDUPE_TTL_SECONDS
    from app.models.domain import WebhookEventModel

    assert WEBHOOK_BODY_DEDUPE_TTL_SECONDS == 86400

    deliv_id = f"race-deliv-{uuid.uuid4().hex}"
    db_session.add(
        WebhookEventModel(
            provider="GITHUB",
            delivery_id=deliv_id,
            event_type="push",
            signature_verified=True,
            sender="octo",
            payload_redacted={},
            processing_status="PROCESSED",
        )
    )
    await db_session.commit()

    payload = {
        "action": "push",
        "repository": {"full_name": "example/race-repo", "clone_url": "https://github.com/example/race-repo.git"},
        "nonce": uuid.uuid4().hex,
    }
    raw_body = json.dumps(payload).encode("utf-8")
    sig = "sha256=" + hmac.new(settings.GITHUB_WEBHOOK_SECRET.encode("utf-8"), msg=raw_body, digestmod=hashlib.sha256).hexdigest()

    # Simulate a concurrent race where the pre-insert SELECT misses the row so INSERT hits Postgres uq_provider_delivery_id
    orig_execute = _AsyncSession.execute

    class _EmptyScalar:
        def scalar_one_or_none(self):
            return None

    async def racing_execute(self, stmt, *args, **kwargs):
        sql = str(stmt)
        if "webhook_events" in sql and "delivery_id" in sql:
            return _EmptyScalar()
        return await orig_execute(self, stmt, *args, **kwargs)

    with patch.object(_AsyncSession, "execute", racing_execute):
        r = await client.post(
            "/api/v1/webhooks/github",
            content=raw_body,
            headers={
                "X-GitHub-Event": "push",
                "X-GitHub-Delivery": deliv_id,
                "X-Hub-Signature-256": sig,
                "Content-Type": "application/json",
            },
        )
    assert r.status_code == 202
    assert r.json()["status"] == "DUPLICATE_IGNORED"
