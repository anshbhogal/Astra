"""Webhook payload body-hash replay deduplication with Redis and in-process LRU fallback."""

from collections import OrderedDict
import hashlib
import time

_WEBHOOK_BODY_LRU: "OrderedDict[str, float]" = OrderedDict()
_WEBHOOK_BODY_LRU_MAX = 4096


def _lru_check_and_record(key: str, ttl_seconds: int) -> bool:
    """Return True if key is a live duplicate; otherwise record it and return False."""
    now = time.monotonic()
    while _WEBHOOK_BODY_LRU:
        oldest_key, oldest_exp = next(iter(_WEBHOOK_BODY_LRU.items()))
        if oldest_exp <= now:
            _WEBHOOK_BODY_LRU.popitem(last=False)
        else:
            break

    existing_exp = _WEBHOOK_BODY_LRU.get(key)
    if existing_exp is not None and existing_exp > now:
        _WEBHOOK_BODY_LRU.move_to_end(key)
        return True

    _WEBHOOK_BODY_LRU[key] = now + ttl_seconds
    _WEBHOOK_BODY_LRU.move_to_end(key)
    if len(_WEBHOOK_BODY_LRU) > _WEBHOOK_BODY_LRU_MAX:
        _WEBHOOK_BODY_LRU.popitem(last=False)
    return False


async def is_duplicate_webhook_body(
    scope: str,
    raw_body: bytes,
    ttl_seconds: int = 3600,
) -> bool:
    """Check and record sha256(raw_body) in Redis (falling back to in-process LRU when Redis is down)."""
    import app.core.security as security_mod

    body_hash = hashlib.sha256(raw_body).hexdigest()
    lru_key = f"{scope}:{body_hash}"
    redis_key = f"webhook:body_sha256:{lru_key}"

    redis = await security_mod.get_redis_client()
    if redis is not None:
        try:
            claimed = await redis.set(redis_key, "1", ex=ttl_seconds, nx=True)
            return not bool(claimed)
        except Exception:
            security_mod._redis_client = None

    return _lru_check_and_record(lru_key, ttl_seconds)
