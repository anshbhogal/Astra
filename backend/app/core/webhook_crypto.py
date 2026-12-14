"""Per-project webhook secret generation, Fernet encryption, and repository/HMAC helpers."""

import hmac
import hashlib
import secrets
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.domain import Project
from engine.cicd.hmac_validator import HMACValidator


def generate_webhook_secret() -> str:
    """Return a high-entropy URL-safe per-project webhook signing secret."""
    return secrets.token_urlsafe(32)


def encrypt_webhook_secret(plaintext: str) -> str:
    fernet = Fernet(settings.get_effective_webhook_encryption_key())
    return fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_webhook_secret(ciphertext: Optional[str]) -> Optional[str]:
    if not ciphertext:
        return None
    try:
        fernet = Fernet(settings.get_effective_webhook_encryption_key())
        return fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, Exception):
        return None


def _normalize_repo_slug(url_or_path: Optional[str]) -> Optional[str]:
    if not url_or_path or not isinstance(url_or_path, str):
        return None
    raw = url_or_path.strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    if parsed.scheme and parsed.hostname:
        path = parsed.path.strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        return f"{parsed.hostname.lower()}/{path.lower()}" if path else None
    cleaned = raw.strip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    return cleaned.lower() or None


def repository_matches_project(payload: Dict[str, Any], project: Project) -> bool:
    """Verify payload.repository matches project.repository_url without substring spoofing."""
    repo_info = payload.get("repository")
    if not isinstance(repo_info, dict) or not repo_info:
        return False

    proj_slug = _normalize_repo_slug(project.repository_url)
    if not proj_slug:
        return False

    # Check full URL fields when present (clone_url / html_url / url)
    url_candidates = [repo_info.get("clone_url"), repo_info.get("html_url"), repo_info.get("url")]
    parsed_urls = [_normalize_repo_slug(u) for u in url_candidates if isinstance(u, str) and u.strip()]
    if any(slug and slug != proj_slug for slug in parsed_urls):
        return False

    full_name = repo_info.get("full_name")
    if isinstance(full_name, str) and full_name.strip():
        clean_full = full_name.strip().strip("/").lower()
        if clean_full.endswith(".git"):
            clean_full = clean_full[:-4]
        # Require host/owner/repo == host + "/" + owner/repo
        if not proj_slug.endswith("/" + clean_full):
            return False
        return True

    return bool(parsed_urls) and all(slug == proj_slug for slug in parsed_urls)


WEBHOOK_MAX_BODY_BYTES = 5 * 1024 * 1024  # 5 MB hard cap prior to HMAC verification


async def read_bounded_webhook_body(
    request: Request,
    max_bytes: int = WEBHOOK_MAX_BODY_BYTES,
) -> bytes:
    """Read raw webhook request body up to max_bytes, raising HTTP 413 before HMAC computation."""
    raw_len = request.headers.get("content-length")
    if raw_len is not None:
        try:
            if int(raw_len) > max_bytes:
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail="Webhook payload exceeds 5 MB limit.",
                )
        except ValueError:
            pass

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail="Webhook payload exceeds 5 MB limit.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def verify_project_webhook_request(
    project_id_str_or_uuid: Any,
    raw_body: bytes,
    x_hub_signature_256: Optional[str],
    db: AsyncSession,
) -> Project:
    """
    Look up non-deleted project and verify HMAC-SHA256 using that project's decrypted secret FIRST.
    Always returns identical HTTP 401 for malformed project_id, unknown project, unconfigured secret, or bad signature.
    """
    import uuid as _uuid

    auth_err = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid webhook signature.",
    )
    try:
        parsed_project_id = (
            project_id_str_or_uuid
            if isinstance(project_id_str_or_uuid, _uuid.UUID)
            else _uuid.UUID(str(project_id_str_or_uuid).strip())
        )
    except (ValueError, AttributeError, TypeError):
        HMACValidator.verify_github_signature(raw_body, x_hub_signature_256, "unused_dummy_key")
        raise auth_err

    proj = (
        await db.execute(
            select(Project).where(
                Project.id == parsed_project_id,
                Project.is_deleted == False,
            )
        )
    ).scalar_one_or_none()
    if proj is None:
        # Constant-ish fallback HMAC verification to reduce timing differences
        HMACValidator.verify_github_signature(raw_body, x_hub_signature_256, "unused_dummy_key")
        raise auth_err

    secret = decrypt_webhook_secret(proj.webhook_secret_encrypted)
    if not secret or not HMACValidator.verify_github_signature(raw_body, x_hub_signature_256, secret):
        raise auth_err

    return proj
