"""Per-project webhook secret generation, Fernet encryption, and repository/HMAC helpers."""

import secrets
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from cryptography.fernet import InvalidToken
from fastapi import HTTPException, Request, status
from slowapi.util import get_remote_address
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.domain import Project
from engine.cicd.hmac_validator import HMACValidator


def generate_webhook_secret() -> str:
    """Return a high-entropy URL-safe per-project webhook signing secret."""
    return secrets.token_urlsafe(32)


def encrypt_webhook_secret(plaintext: str) -> str:
    fernet = settings.get_effective_webhook_fernet()
    return fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_webhook_secret(ciphertext: Optional[str]) -> Optional[str]:
    if not ciphertext:
        return None
    try:
        fernet = settings.get_effective_webhook_fernet()
        return fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, Exception):
        return None


def encrypt_notification_target(plaintext: str) -> str:
    fernet = settings.get_effective_notification_fernet()
    return fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_notification_target(ciphertext: Optional[str]) -> Optional[str]:
    if not ciphertext:
        return None
    if ciphertext.startswith("enc_v1:"):
        return ciphertext[len("enc_v1:"):]
    try:
        fernet = settings.get_effective_notification_fernet()
        return fernet.decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, Exception):
        return None


def encrypt_repo_access_token(plaintext: str) -> str:
    fernet = settings.get_effective_repo_token_fernet()
    return fernet.encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_repo_access_token(ciphertext: Optional[str]) -> Optional[str]:
    if not ciphertext:
        return None
    try:
        fernet = settings.get_effective_repo_token_fernet()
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
_FAILED_SIG_WINDOW_SECONDS = 60.0
_FAILED_SIG_MAX_PER_KEY = 20
_FAILED_SIG_MAX_PER_IP = 200
_FAILED_SIG_BUCKET_MAX_ENTRIES = 10_000
_FAILED_SIG_BUCKETS: "OrderedDict[Tuple[str, str], List[float]]" = OrderedDict()
_FAILED_SIG_IP_BUCKETS: "OrderedDict[str, List[float]]" = OrderedDict()


def canonicalize_webhook_project_key(raw_key: Any) -> str:
    """Canonicalize project key to a lowercase 36-char UUID string, or 'invalid'."""
    import uuid as _uuid

    if isinstance(raw_key, _uuid.UUID):
        return str(raw_key)
    if not isinstance(raw_key, str):
        return "invalid"
    trimmed = raw_key.strip()
    if not trimmed or len(trimmed) > 64:
        return "invalid"
    try:
        return str(_uuid.UUID(trimmed))
    except (ValueError, AttributeError, TypeError):
        return "invalid"


def webhook_ip_project_rate_key(request: Request) -> str:
    """Rate-limit webhook deliveries per (client_ip, canonical project_id) pair."""
    client_ip = (get_remote_address(request) or "127.0.0.1").strip()[:64]
    pid = canonicalize_webhook_project_key(request.path_params.get("project_id"))
    return f"{client_ip}:{pid}"


def _update_lru_bucket(
    buckets: "OrderedDict[Any, List[float]]",
    key: Any,
    now: float,
    cutoff: float,
    max_attempts: int,
    *,
    increment: bool,
) -> bool:
    recent = [ts for ts in buckets.get(key, []) if ts > cutoff]
    if len(recent) >= max_attempts:
        buckets[key] = recent
        buckets.move_to_end(key)
        return False
    if increment:
        recent.append(now)
    if recent:
        buckets[key] = recent
        buckets.move_to_end(key)
        while len(buckets) > _FAILED_SIG_BUCKET_MAX_ENTRIES:
            buckets.popitem(last=False)
    elif key in buckets:
        del buckets[key]
    return True


def _enforce_failed_sig_limit(
    client_ip: str,
    project_key: str = "invalid",
    *,
    increment: bool = False,
) -> None:
    from app.core.rate_limit import limiter

    if not getattr(limiter, "enabled", True):
        return
    now = time.monotonic()
    cutoff = now - _FAILED_SIG_WINDOW_SECONDS
    ip_key = (client_ip or "127.0.0.1").strip()[:64]
    canon_key = canonicalize_webhook_project_key(project_key)
    pair_key = (ip_key, canon_key)

    pair_ok = _update_lru_bucket(
        _FAILED_SIG_BUCKETS,
        pair_key,
        now,
        cutoff,
        _FAILED_SIG_MAX_PER_KEY,
        increment=False,
    )
    ip_ok = _update_lru_bucket(
        _FAILED_SIG_IP_BUCKETS,
        ip_key,
        now,
        cutoff,
        _FAILED_SIG_MAX_PER_IP,
        increment=False,
    )
    if not pair_ok or not ip_ok:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed webhook signature attempts.",
        )

    if increment:
        _update_lru_bucket(
            _FAILED_SIG_BUCKETS,
            pair_key,
            now,
            cutoff,
            _FAILED_SIG_MAX_PER_KEY,
            increment=True,
        )
        _update_lru_bucket(
            _FAILED_SIG_IP_BUCKETS,
            ip_key,
            now,
            cutoff,
            _FAILED_SIG_MAX_PER_IP,
            increment=True,
        )


async def enforce_failed_sig_limit(
    client_ip: str,
    project_key: str = "invalid",
    *,
    increment: bool = False,
) -> None:
    """Enforce per-(IP, canonical project) and per-IP failed-signature limits in Redis with bounded LRU fallback."""
    from app.core.rate_limit import limiter
    import app.core.security as security_mod

    if not getattr(limiter, "enabled", True):
        return

    ip_key = (client_ip or "127.0.0.1").strip()[:64]
    canon_key = canonicalize_webhook_project_key(project_key)
    pair_rkey = f"webhook:failed_sig:{ip_key}:{canon_key}"
    ip_rkey = f"webhook:failed_sig_ip:{ip_key}"
    window_sec = int(_FAILED_SIG_WINDOW_SECONDS)

    redis = await security_mod.get_redis_client()
    if redis is not None:
        try:
            raw_pair = await redis.get(pair_rkey)
            raw_ip = await redis.get(ip_rkey)
            if int(raw_pair or 0) >= _FAILED_SIG_MAX_PER_KEY or int(raw_ip or 0) >= _FAILED_SIG_MAX_PER_IP:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many failed webhook signature attempts.",
                )
            if increment:
                new_pair = await redis.incr(pair_rkey)
                if new_pair == 1:
                    await redis.expire(pair_rkey, window_sec)
                new_ip = await redis.incr(ip_rkey)
                if new_ip == 1:
                    await redis.expire(ip_rkey, window_sec)
                if new_pair > _FAILED_SIG_MAX_PER_KEY or new_ip > _FAILED_SIG_MAX_PER_IP:
                    raise HTTPException(
                        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                        detail="Too many failed webhook signature attempts.",
                    )
            return
        except HTTPException:
            raise
        except security_mod._TRANSIENT_REDIS_ERRORS:
            security_mod.trip_redis_circuit()
        except Exception:
            pass

    _enforce_failed_sig_limit(ip_key, canon_key, increment=increment)


_HTTP_413 = getattr(status, "HTTP_413_CONTENT_TOO_LARGE", 413)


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
                    status_code=_HTTP_413,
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
                status_code=_HTTP_413,
                detail="Webhook payload exceeds 5 MB limit.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def verify_project_webhook_request(
    project_id_str_or_uuid: Any,
    raw_body: bytes,
    x_hub_signature_256: Optional[str],
    db: AsyncSession,
    client_ip: str = "127.0.0.1",
) -> Project:
    """
    Look up non-deleted project and verify HMAC-SHA256 using that project's decrypted secret FIRST.
    Always computes an HMAC (using a dummy fallback key when unknown/unconfigured) and enforces a strict per-IP failed-signature cap.
    """
    import uuid as _uuid

    project_key = canonicalize_webhook_project_key(
        str(project_id_str_or_uuid) if project_id_str_or_uuid is not None else "invalid"
    )
    await enforce_failed_sig_limit(client_ip, project_key, increment=False)

    auth_err = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid webhook signature.",
    )
    parsed_project_id: Optional[_uuid.UUID] = None
    try:
        parsed_project_id = (
            project_id_str_or_uuid
            if isinstance(project_id_str_or_uuid, _uuid.UUID)
            else _uuid.UUID(str(project_id_str_or_uuid).strip())
        )
    except (ValueError, AttributeError, TypeError):
        parsed_project_id = None

    proj = None
    if parsed_project_id is not None:
        proj = (
            await db.execute(
                select(Project).where(
                    Project.id == parsed_project_id,
                    Project.is_deleted == False,
                )
            )
        ).scalar_one_or_none()

    secret = decrypt_webhook_secret(proj.webhook_secret_encrypted) if proj is not None else None
    sig_ok = HMACValidator.verify_github_signature(
        raw_body,
        x_hub_signature_256,
        secret if secret else "unused_dummy_key",
    )
    if proj is None or not secret or not sig_ok:
        await enforce_failed_sig_limit(client_ip, project_key, increment=True)
        raise auth_err

    return proj
