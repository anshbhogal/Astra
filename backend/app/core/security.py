import asyncio
import json
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional, Any, Dict, Tuple

import jwt
import redis.asyncio as aioredis
import redis.exceptions as redis_exc
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.config import settings
from app.db.session import get_db
from app.models.domain import User, UserRole

# Password hashing context using modern Argon2 via pwdlib
password_hash_context = PasswordHash((Argon2Hasher(),))

# OAuth2 bearer scheme pointing to login route
oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{settings.API_V1_STR}/auth/login")

_redis_client: Optional[aioredis.Redis] = None
_redis_client_loop_id: Optional[int] = None
_redis_circuit_open_until: float = 0.0
_REDIS_CIRCUIT_COOLDOWN_SECONDS: float = 8.0


_TRANSIENT_REDIS_ERRORS = (
    redis_exc.ConnectionError,
    redis_exc.TimeoutError,
    asyncio.TimeoutError,
    ConnectionError,
    TimeoutError,
    OSError,
)


def trip_redis_circuit(cooldown_seconds: Optional[float] = None) -> None:
    """Open the Redis circuit breaker so callers fast-fail without blocking on reconnects."""
    global _redis_client, _redis_client_loop_id, _redis_circuit_open_until
    _redis_client = None
    _redis_client_loop_id = None
    ttl = _REDIS_CIRCUIT_COOLDOWN_SECONDS if cooldown_seconds is None else float(cooldown_seconds)
    _redis_circuit_open_until = time.monotonic() + max(1.0, ttl)

# In-memory fallback JTI denylist (jti -> expiration unix timestamp).
#
# Redis-down revocation policy:
# - When Redis is unavailable, `logout` records the token's `jti` here so revoked tokens
#   are rejected (401) on this worker process, while ordinary authenticated reads remain
#   available (fail-open after checking the local denylist).
# - Sensitive endpoints (`/auth/refresh` and admin-only routes) fail closed with HTTP 503.
# - Tradeoff: in a multi-worker deployment during a Redis outage, a logout on one worker
#   is not shared with sibling workers until Redis recovers.
_LOCAL_JTI_DENYLIST: Dict[str, float] = {}
_LOCAL_JTI_MAX_ENTRIES = 10000


def _prune_local_jti_denylist(now: float) -> None:
    expired = [k for k, exp_ts in _LOCAL_JTI_DENYLIST.items() if exp_ts <= now]
    for k in expired:
        _LOCAL_JTI_DENYLIST.pop(k, None)
    while len(_LOCAL_JTI_DENYLIST) > _LOCAL_JTI_MAX_ENTRIES:
        oldest_key = next(iter(_LOCAL_JTI_DENYLIST))
        _LOCAL_JTI_DENYLIST.pop(oldest_key, None)


def _record_local_jti_revocation(jti: str, exp_ts: float) -> None:
    now = time.time()
    _prune_local_jti_denylist(now)
    if exp_ts > now:
        _LOCAL_JTI_DENYLIST[jti] = exp_ts


def _is_locally_revoked(jti: str) -> bool:
    exp_ts = _LOCAL_JTI_DENYLIST.get(jti)
    if exp_ts is None:
        return False
    if exp_ts <= time.time():
        _LOCAL_JTI_DENYLIST.pop(jti, None)
        return False
    return True


async def get_redis_client() -> Optional[aioredis.Redis]:
    import asyncio
    global _redis_client, _redis_client_loop_id, _redis_circuit_open_until
    if time.monotonic() < _redis_circuit_open_until:
        return None
    try:
        current_loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        current_loop_id = None
    if _redis_client is not None and current_loop_id is not None and _redis_client_loop_id != current_loop_id:
        _redis_client = None
        _redis_client_loop_id = None
    if _redis_client is None:
        try:
            client = aioredis.from_url(
                settings.REDIS_URL,
                decode_responses=True,
                socket_timeout=1.0,
                socket_connect_timeout=1.0
            )
            await client.ping()
            _redis_client = client
            _redis_client_loop_id = current_loop_id
            _redis_circuit_open_until = 0.0
        except _TRANSIENT_REDIS_ERRORS:
            trip_redis_circuit()
            return None
        except Exception:
            _redis_client = None
            _redis_client_loop_id = None
            return None
    return _redis_client


async def is_redis_available() -> bool:
    """Verify whether the Redis session/revocation store is currently reachable."""
    if time.monotonic() < _redis_circuit_open_until:
        return False
    redis = await get_redis_client()
    if not redis:
        return False
    try:
        await redis.ping()
        return True
    except _TRANSIENT_REDIS_ERRORS:
        trip_redis_circuit()
        return False
    except Exception:
        return False


def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        return password_hash_context.verify(plain_password, hashed_password)
    except Exception:
        return False


def get_password_hash(password: str) -> str:
    return password_hash_context.hash(password)


def create_access_token(
    subject: Any,
    token_version: int = 1,
    expires_delta: Optional[timedelta] = None
) -> str:
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)

    jti = str(uuid.uuid4())
    to_encode: Dict[str, Any] = {
        "sub": str(subject),
        "jti": jti,
        "token_version": token_version,
        "type": "access",
        "exp": expire,
        "iat": datetime.now(timezone.utc)
    }
    encoded_jwt = jwt.encode(to_encode, settings.JWT_SECRET, algorithm=settings.JWT_ALGORITHM)
    return encoded_jwt


def decode_token(token: str) -> Optional[Dict[str, Any]]:
    try:
        payload = jwt.decode(token, settings.JWT_SECRET, algorithms=[settings.JWT_ALGORITHM])
        return payload
    except (jwt.PyJWTError, Exception):
        return None


async def create_refresh_token(user_id: uuid.UUID, token_version: int) -> str:
    token = secrets.token_urlsafe(48)
    ttl_seconds = settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400
    redis = await get_redis_client()
    if redis:
        try:
            key = f"refresh_token:{token}"
            val = json.dumps({"user_id": str(user_id), "token_version": token_version})
            await redis.set(key, val, ex=ttl_seconds)
        except Exception:
            pass
    return token


async def verify_and_rotate_refresh_token(
    db: AsyncSession,
    refresh_token: str
) -> Tuple[User, str, str]:
    global _redis_client
    redis = await get_redis_client()
    if not redis:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Session revocation cache unavailable"
        )
    key = f"refresh_token:{refresh_token}"
    raw = None
    try:
        raw = await redis.get(key)
    except _TRANSIENT_REDIS_ERRORS:
        trip_redis_circuit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to query session revocation cache"
        )
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to query session revocation cache"
        )

    if not raw:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token"
        )

    data = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
    user_id_str = data.get("user_id")
    stored_token_version = data.get("token_version")

    user_uuid = uuid.UUID(user_id_str)
    stmt = select(User).where(User.id == user_uuid, User.is_deleted == False)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    if not user:
        try:
            await redis.delete(key)
        except Exception:
            pass
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")

    if not user.is_active:
        try:
            await redis.delete(key)
        except Exception:
            pass
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User account is inactive")

    if not user.is_approved and user.role != UserRole.ADMIN:
        try:
            await redis.delete(key)
        except Exception:
            pass
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="User account is pending administrator approval")

    if user.token_version != stored_token_version:
        try:
            await redis.delete(key)
        except Exception:
            pass
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Session expired due to credential update, please log in again")

    # Rotate: delete old refresh token
    try:
        await redis.delete(key)
    except Exception:
        pass

    new_refresh_token = await create_refresh_token(user.id, user.token_version)
    new_access_token = create_access_token(user.id, token_version=user.token_version)
    return user, new_access_token, new_refresh_token


async def revoke_token(token: str, refresh_token: Optional[str] = None) -> None:
    """Revoke an access token in both the local in-memory denylist and Redis (when reachable)."""
    global _redis_client
    redis = await get_redis_client()
    payload = decode_token(token)
    if payload:
        jti = payload.get("jti")
        exp = payload.get("exp")
        if jti and exp:
            # Always record locally so single-worker logout remains enforced when Redis is down.
            _record_local_jti_revocation(str(jti), float(exp))
            if redis:
                now = datetime.now(timezone.utc).timestamp()
                remaining_seconds = max(1, int(exp - now))
                try:
                    await redis.set(f"denylist:jti:{jti}", "revoked", ex=remaining_seconds)
                except Exception:
                    _redis_client = None

    if refresh_token and redis:
        try:
            await redis.delete(f"refresh_token:{refresh_token}")
        except Exception:
            _redis_client = None


async def get_current_user(
    token: str = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db)
) -> User:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate authentication credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )

    payload = decode_token(token)
    if payload is None:
        raise credentials_exception

    # Check JTI denylist: local in-memory denylist first (works during Redis outage), then Redis.
    jti = payload.get("jti")
    if jti:
        if _is_locally_revoked(str(jti)):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication token has been revoked",
                headers={"WWW-Authenticate": "Bearer"},
            )
        redis = await get_redis_client()
        if redis:
            try:
                is_revoked = await redis.get(f"denylist:jti:{jti}")
                if is_revoked:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Authentication token has been revoked",
                        headers={"WWW-Authenticate": "Bearer"},
                    )
            except HTTPException:
                raise
            except _TRANSIENT_REDIS_ERRORS:
                trip_redis_circuit()
            except Exception:
                pass

    user_id_str: str = payload.get("sub")
    if user_id_str is None:
        raise credentials_exception

    try:
        user_uuid = uuid.UUID(user_id_str)
    except (ValueError, TypeError):
        raise credentials_exception

    stmt = select(User).where(User.id == user_uuid, User.is_deleted == False)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    if user is None:
        raise credentials_exception

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User account is inactive"
        )

    # Check token version
    token_version = payload.get("token_version")
    if token_version is not None and token_version != user.token_version:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session expired due to security changes, please log in again",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Enforce is_approved
    if not user.is_approved and user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is pending administrator approval before you can access the platform."
        )

    return user
