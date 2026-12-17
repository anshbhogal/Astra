"""Webhook payload body-hash replay deduplication with Redis and in-process LRU fallback."""

from collections import OrderedDict
import hashlib
import time

WEBHOOK_BODY_DEDUPE_TTL_SECONDS = 86400
_WEBHOOK_BODY_LRU: "OrderedDict[str, float]" = OrderedDict()
_WEBHOOK_BODY_LRU_MAX = 4096


def _prune_lru(now: float) -> None:
    while _WEBHOOK_BODY_LRU:
        oldest_key, oldest_exp = next(iter(_WEBHOOK_BODY_LRU.items()))
        if oldest_exp <= now:
            _WEBHOOK_BODY_LRU.popitem(last=False)
        else:
            break


def _lru_is_seen(key: str) -> bool:
    now = time.monotonic()
    _prune_lru(now)
    existing_exp = _WEBHOOK_BODY_LRU.get(key)
    if existing_exp is not None and existing_exp > now:
        _WEBHOOK_BODY_LRU.move_to_end(key)
        return True
    return False


def _lru_record(key: str, ttl_seconds: int) -> None:
    now = time.monotonic()
    _prune_lru(now)
    _WEBHOOK_BODY_LRU[key] = now + ttl_seconds
    _WEBHOOK_BODY_LRU.move_to_end(key)
    if len(_WEBHOOK_BODY_LRU) > _WEBHOOK_BODY_LRU_MAX:
        _WEBHOOK_BODY_LRU.popitem(last=False)


async def is_webhook_body_seen(scope: str, raw_body: bytes) -> bool:
    """Check whether sha256(raw_body) has already been committed (Redis first, LRU fallback)."""
    import app.core.security as security_mod

    body_hash = hashlib.sha256(raw_body).hexdigest()
    lru_key = f"{scope}:{body_hash}"
    redis_key = f"webhook:body_sha256:{lru_key}"

    redis = await security_mod.get_redis_client()
    if redis is not None and callable(getattr(redis, "get", None)):
        try:
            return bool(await redis.get(redis_key))
        except (OSError, TimeoutError, security_mod.aioredis.RedisError):
            security_mod.trip_redis_circuit()
        except Exception:
            pass

    return _lru_is_seen(lru_key)


async def record_webhook_body(
    scope: str,
    raw_body: bytes,
    ttl_seconds: int = WEBHOOK_BODY_DEDUPE_TTL_SECONDS,
) -> None:
    """Commit sha256(raw_body) after successful webhook processing (Redis with LRU fallback)."""
    import app.core.security as security_mod

    body_hash = hashlib.sha256(raw_body).hexdigest()
    lru_key = f"{scope}:{body_hash}"
    redis_key = f"webhook:body_sha256:{lru_key}"

    redis = await security_mod.get_redis_client()
    if redis is not None and callable(getattr(redis, "set", None)):
        try:
            await redis.set(redis_key, "1", ex=ttl_seconds)
            return
        except (OSError, TimeoutError, security_mod.aioredis.RedisError):
            security_mod.trip_redis_circuit()
        except Exception:
            pass

    _lru_record(lru_key, ttl_seconds)
