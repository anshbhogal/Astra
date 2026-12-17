"""Public Webhook Gateway Router for GitHub & CI/CD Events."""

import hashlib
import json
import uuid
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from slowapi.util import get_remote_address
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import webhook_crypto
from app.core.config import settings
from app.core.rate_limit import limiter
from app.core.webhook_crypto import (
    read_bounded_webhook_body,
    repository_matches_project,
    webhook_ip_project_rate_key,
)
from app.core.webhook_dedupe import is_webhook_body_seen, record_webhook_body
from app.db.session import get_db
from app.models.domain import Project, WebhookEventModel
from engine.analysis.redactor import EvidenceRedactor
from engine.cicd.hmac_validator import HMACValidator

router = APIRouter()


def _redact_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        raw_str = json.dumps(payload)
        redacted_str = EvidenceRedactor.redact_text(raw_str)
        return json.loads(redacted_str)
    except Exception:
        return {"summary": "payload_redaction_failed"}


async def _process_github_webhook_payload(
    *,
    raw_body: bytes,
    x_github_event: Optional[str],
    x_github_delivery: Optional[str],
    db: AsyncSession,
    project: Optional[Project],
) -> Dict[str, Any]:
    if not x_github_delivery or not x_github_delivery.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing required X-GitHub-Delivery header.",
        )
    delivery_id = x_github_delivery.strip()

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid JSON payload format.",
        )

    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Payload must be a JSON object.",
        )

    if project is not None and not repository_matches_project(payload, project):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Webhook payload repository does not match project.",
        )

    body_sha = hashlib.sha256(raw_body).hexdigest()
    event_type = x_github_event or payload.get("action") or "unknown"
    body_scope = f"github:{project.id}" if project is not None else "github:global"

    existing_delivery = (
        await db.execute(
            select(WebhookEventModel).where(
                WebhookEventModel.provider == "GITHUB",
                WebhookEventModel.delivery_id == delivery_id,
            )
        )
    ).scalar_one_or_none()
    if existing_delivery:
        return {
            "status": "DUPLICATE_IGNORED",
            "message": f"Webhook delivery '{delivery_id}' has already been processed.",
            "delivery_id": delivery_id,
        }

    project_filter = (
        WebhookEventModel.project_id == project.id
        if project is not None
        else WebhookEventModel.project_id.is_(None)
    )
    existing_body = (
        await db.execute(
            select(WebhookEventModel)
            .where(
                WebhookEventModel.provider == "GITHUB",
                project_filter,
                WebhookEventModel.body_sha256 == body_sha,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing_body or await is_webhook_body_seen(body_scope, raw_body):
        return {
            "status": "DUPLICATE_IGNORED",
            "message": "Duplicate webhook payload body has already been processed.",
            "delivery_id": delivery_id,
        }

    repo_info = payload.get("repository", {})
    repo_full_name = repo_info.get("full_name", "") if isinstance(repo_info, dict) else ""
    clone_url = repo_info.get("clone_url", "") if isinstance(repo_info, dict) else ""
    sender = (
        payload.get("sender", {}).get("login", "github_webhook")
        if isinstance(payload.get("sender"), dict)
        else "github_webhook"
    )

    if project is None:
        project_stmt = select(Project).where(
            (Project.repository_url.ilike(f"%{repo_full_name}%"))
            | (Project.repository_url == clone_url)
        )
        project = (await db.execute(project_stmt)).scalars().first()

    redacted_payload = _redact_payload(payload)

    event_record = WebhookEventModel(
        project_id=project.id if project else None,
        provider="GITHUB",
        delivery_id=delivery_id,
        body_sha256=body_sha,
        event_type=event_type,
        signature_verified=True,
        sender=sender,
        payload_redacted=redacted_payload,
        processing_status="PROCESSED" if project else "IGNORED_UNMAPPED_REPO",
    )
    db.add(event_record)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        orig_msg = str(getattr(exc, "orig", exc)).lower()
        pgcode = getattr(getattr(exc, "orig", None), "pgcode", None)
        if pgcode == "23505" or "uq_provider_delivery_id" in orig_msg or "unique" in orig_msg:
            return {
                "status": "DUPLICATE_IGNORED",
                "message": f"Webhook delivery '{delivery_id}' has already been processed.",
                "delivery_id": delivery_id,
            }
        raise
    except Exception:
        await db.rollback()
        raise
    await record_webhook_body(body_scope, raw_body)

    if not project:
        return {
            "status": "ACCEPTED",
            "message": f"Webhook received, but no ASTRA project matched repository '{repo_full_name}'.",
            "delivery_id": delivery_id,
        }

    from app.tasks.cicd_tasks import process_github_webhook_task
    from app.core.celery_dispatch import dispatch_task

    task = await dispatch_task(
        process_github_webhook_task,
        str(event_record.id),
        db=db,
        record=event_record,
        status_field="processing_status",
        failed_status="FAILED",
        project_id=project.id,
    )
    task_id = task.id

    return {
        "status": "ACCEPTED",
        "message": "Webhook payload verified and queued for processing.",
        "delivery_id": delivery_id,
        "event_id": str(event_record.id),
        "project_id": str(project.id),
        "task_id": task_id,
    }


@router.post("/webhooks/github/{project_id}", status_code=status.HTTP_202_ACCEPTED)
@limiter.limit("600/minute", key_func=webhook_ip_project_rate_key)
async def handle_project_github_webhook(
    project_id: str,
    request: Request,
    x_github_event: Optional[str] = Header(None, alias="X-GitHub-Event"),
    x_github_delivery: Optional[str] = Header(None, alias="X-GitHub-Delivery"),
    x_hub_signature_256: Optional[str] = Header(None, alias="X-Hub-Signature-256"),
    db: AsyncSession = Depends(get_db),
):
    """Per-project GitHub webhook verifying body size cap and project-scoped Fernet secret before payload parsing."""
    raw_body = await read_bounded_webhook_body(request)
    client_ip = get_remote_address(request) or "127.0.0.1"
    project = await webhook_crypto.verify_project_webhook_request(
        project_id, raw_body, x_hub_signature_256, db, client_ip=client_ip
    )
    return await _process_github_webhook_payload(
        raw_body=raw_body,
        x_github_event=x_github_event,
        x_github_delivery=x_github_delivery,
        db=db,
        project=project,
    )


@router.post("/webhooks/github", status_code=status.HTTP_202_ACCEPTED)
async def handle_github_webhook(
    request: Request,
    x_github_event: Optional[str] = Header(None, alias="X-GitHub-Event"),
    x_github_delivery: Optional[str] = Header(None, alias="X-GitHub-Delivery"),
    x_hub_signature_256: Optional[str] = Header(None, alias="X-Hub-Signature-256"),
    db: AsyncSession = Depends(get_db),
):
    """Legacy global GitHub webhook endpoint gated by ALLOW_GLOBAL_WEBHOOK_SECRET."""
    if not settings.allow_global_webhook_secret:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature.",
        )

    raw_body = await read_bounded_webhook_body(request)
    secret = settings.GITHUB_WEBHOOK_SECRET

    if not HMACValidator.verify_github_signature(raw_body, x_hub_signature_256, secret):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing X-Hub-Signature-256 header signature.",
        )

    return await _process_github_webhook_payload(
        raw_body=raw_body,
        x_github_event=x_github_event,
        x_github_delivery=x_github_delivery,
        db=db,
        project=None,
    )
