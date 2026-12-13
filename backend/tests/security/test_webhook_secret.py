"""Security tests for Phase 0 Task P0-5: Webhook HMAC Secret and Validation."""

import hashlib
import hmac
import json
import pytest
from httpx import AsyncClient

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
