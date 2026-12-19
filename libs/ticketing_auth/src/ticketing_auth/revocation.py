"""Per-user revocation cut-offs, shared through the Django cache (Redis).

The User Service sets `tokens_valid_after` when a password/role/status changes
or the user logs out everywhere. Phase 7 delivers that as a
`user.tokens_revoked {user_id, revoked_before}` event; the consumer calls
record_revocation(). Until then the cut-off can be recorded by tests or an
admin command, and the CHECK below is already enforced on every request.

Comparison is identical to the User Service (ADR-016):  iat < revoked_before -> revoked.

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


def record_revocation(user_id, revoked_before: int) -> int:
    """Store a cut-off. Keeps the LATEST one: events may arrive out of order.

    The key only needs to live as long as a token issued before the cut-off
    could still be valid (access TTL + leeway); after that it blocks nothing.
    get-then-set is not atomic; two racing events could keep the smaller
    cut-off. Phase 7 makes this atomic (a Lua script or SET with GET).
    """
    cache = _cache()
    current = cache.get(_key(user_id))
    value = max(int(revoked_before), int(current or 0))
    cache.set(_key(user_id), value, timeout=auth_setting("REVOCATION_TTL_SECONDS"))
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
