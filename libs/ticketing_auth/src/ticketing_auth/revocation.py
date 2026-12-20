"""Per-user revocation cut-offs, shared through the Django cache (Redis).

The User Service sets `tokens_valid_after` when a password/role/status changes
or the user logs out everywhere. Phase 7 delivers that as a
`user.tokens_revoked {user_id, revoked_before}` event; the consumer calls
record_revocation().

Comparison is identical to the User Service (ADR-016):  iat < revoked_before -> revoked.

Phase 7: the User Service publishes `user.tokens_revoked`; ticketing_auth.events
handles it by calling record_revocation() (atomic via a Redis Lua script).

Failure policy: if Redis is down we cannot read cut-offs. We FAIL OPEN (accept
the token) and log. The exposure is bounded: an access token lives at most
ACCESS_TOKEN_TTL (5 min). Failing closed would turn a Redis blip into a
platform-wide 401 storm that logs everyone out.
"""

import logging

from django.core.cache import caches

from .app_settings import auth_setting

logger = logging.getLogger(__name__)


def _key(user_id) -> str:
    return f"auth:revoked_before:{user_id}"


def _cache():
    return caches[auth_setting("CACHE_ALIAS")]


# Atomic "keep the larger value" in ONE Redis round trip. Lua scripts run
# atomically inside Redis: no other command can interleave between GET and SET.
_MAX_LUA = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
local new = tonumber(ARGV[1])
if new > current then
  redis.call('SET', KEYS[1], new, 'EX', ARGV[2])
  return new
end
redis.call('EXPIRE', KEYS[1], ARGV[2])
return current
"""


def record_revocation(user_id, revoked_before: int) -> int:
    """Store a cut-off. Keeps the LATEST one: events may arrive out of order
    or twice, and an older cut-off must never overwrite a newer one.

    With Django's RedisCache this is a Lua script (atomic). With any other
    cache backend (tests use locmem) it falls back to get-then-set, which is
    fine for a single process.
    """
    cache = _cache()
    ttl = auth_setting("REVOCATION_TTL_SECONDS")
    key = _key(user_id)
    raw_client = getattr(getattr(cache, "_cache", None), "get_client", None)
    if raw_client is not None and cache.__class__.__name__ == "RedisCache":
        # make_key adds Django's KEY_PREFIX/version, so readers via cache.get() find it.
        # Django's Redis serializer stores ints as plain integers, so the
        # value written by Lua reads back as an int.
        return int(raw_client(write=True).eval(_MAX_LUA, 1, cache.make_key(key), int(revoked_before), ttl))
    current = cache.get(key)
    value = max(int(revoked_before), int(current or 0))
    cache.set(key, value, timeout=ttl)
    return value


def revoked_before(user_id) -> int | None:
    try:
        value = _cache().get(_key(user_id))
    except Exception:  # noqa: BLE001
        logger.warning("revocation store unavailable; failing open", exc_info=True)
        return None
    return int(value) if value is not None else None


def is_revoked(claims: dict) -> bool:
    cutoff = revoked_before(claims["sub"])
    return cutoff is not None and claims["iat"] < cutoff
