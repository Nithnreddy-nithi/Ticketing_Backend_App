"""Rate limiting that survives a Redis outage.

DRF's throttles store counters in the Django cache (Redis here). If Redis is
down, the stock throttle raises and every login returns 500: a Redis blip
becomes a full authentication outage.

Fail-open vs fail-closed is a real trade-off:
  * fail-open  (this class): during the outage, brute-force protection is off,
    but users can still log in.
  * fail-closed: secure, but Redis becomes a hard dependency of login.
We choose fail-open and log loudly; Argon2's cost still limits guessing speed.
"""

import logging

from rest_framework.throttling import ScopedRateThrottle

logger = logging.getLogger(__name__)


class FailOpenScopedRateThrottle(ScopedRateThrottle):
    def allow_request(self, request, view):
        try:
            return super().allow_request(request, view)
        except Exception:  # noqa: BLE001 - any cache failure
            logger.warning("rate-limit store unavailable; failing open", exc_info=True)
            return True
