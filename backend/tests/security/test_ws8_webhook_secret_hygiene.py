"""WS8(7) permanent test: plaintext webhook secret at creation never appears in logs, audit rows, DB columns, or GET responses."""

import json
import logging

import pytest
from sqlalchemy import select

from app.models.domain import AuditLog, Project


@pytest.mark.asyncio
async def test_plaintext_webhook_secret_never_logged_audited_or_reexposed(
    client, db_session, dev_headers, caplog
):
    with caplog.at_level(logging.DEBUG):
        create_resp = await client.post(
            "/api/v1/projects/",
            json={
                "name": "WS8 Secret Hygiene Proj",
                "description": "Verify no secret leaks",
                "repository_url": "https://github.com/acme/ws8-secret-hygiene.git",
                "default_branch": "main",
                "language_framework": "PYTHON_FASTAPI",
            },
            headers=dev_headers,
        )
    assert create_resp.status_code == 201, create_resp.text
    created_body = create_resp.json()
    secret = created_body.get("webhook_secret")
    assert isinstance(secret, str) and len(secret) >= 32
    assert created_body.get("webhook_secret_configured") is True

    # 1. Never in logs (DEBUG through CRITICAL)
    assert secret not in caplog.text, "Plaintext webhook_secret leaked into application logs!"

    # 2. Never in AuditLog rows
    audit_rows = (await db_session.execute(select(AuditLog))).scalars().all()
    for row in audit_rows:
        serialized = json.dumps(row.details or {})
        assert secret not in serialized, f"Plaintext webhook_secret leaked in AuditLog {row.action}"
        assert "webhook_secret" not in serialized

    # 3. Stored encrypted on Project row (never plaintext)
    proj_id = created_body["id"]
    import uuid as _uuid

    proj_row = (await db_session.execute(select(Project).where(Project.id == _uuid.UUID(proj_id)))).scalar_one()
    assert proj_row.webhook_secret_encrypted
    assert secret not in proj_row.webhook_secret_encrypted

    # 4. Never returned in subsequent GET project or list responses
    get_resp = await client.get(f"/api/v1/projects/{proj_id}", headers=dev_headers)
    assert get_resp.status_code == 200
    assert secret not in get_resp.text
    assert "webhook_secret" not in get_resp.json()

    list_resp = await client.get("/api/v1/projects/", headers=dev_headers)
    assert list_resp.status_code == 200
    assert secret not in list_resp.text

    # 5. Rotation also never logs or audits plaintext
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        rot_resp = await client.post(f"/api/v1/projects/{proj_id}/webhook-secret/rotate", headers=dev_headers)
    assert rot_resp.status_code == 200, rot_resp.text
    rotated = rot_resp.json().get("webhook_secret")
    assert isinstance(rotated, str) and rotated != secret
    assert rotated not in caplog.text
    assert secret not in caplog.text
    audit_rows_after = (await db_session.execute(select(AuditLog))).scalars().all()
    for row in audit_rows_after:
        assert rotated not in json.dumps(row.details or {})
