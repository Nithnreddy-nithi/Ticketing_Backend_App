"""Settings for ticketing_auth, read from Django settings.TICKETING_AUTH.

    TICKETING_AUTH = {
        "JWKS_URL": "http://user-service:8000/.well-known/jwks.json",
        "ISSUER": "ticketing-user-service",
        "AUDIENCE": "ticketing-api",
    }

Everything else has a default. Values are read on every access (not cached at
import) so tests can override them with the `settings` fixture.
"""

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

DEFAULTS = {
    "JWKS_URL": None,                 # required
    "ISSUER": "ticketing-user-service",
    "AUDIENCE": "ticketing-api",
    "ALGORITHMS": ["RS256"],          # allow-list; never taken from the token
    "LEEWAY_SECONDS": 30,
    # How long fetched keys count as fresh. A Cache-Control max-age sent by
    # the User Service wins if it is SHORTER than this.
    "JWKS_CACHE_SECONDS": 300,
    # Unknown kid -> refetch, but at most once per this interval per process.
    # Stops forged tokens with random kids from hammering the User Service.
    "JWKS_MIN_REFETCH_SECONDS": 60,
    # If the User Service is unreachable, keep using the last good keys for
    # this long after they went stale. After that, fail closed (503).
    "JWKS_STALE_SECONDS": 6 * 3600,
    "JWKS_HTTP_TIMEOUT_SECONDS": 2.0,
    # Django cache alias used for the shared last-good JWKS and revocation
    # cut-offs (Redis in Docker, locmem in tests).
    "CACHE_ALIAS": "default",
    "VALID_ROLES": ["customer", "organizer", "admin"],
    # How long a revocation cut-off is kept. Must exceed the User Service's
    # ACCESS_TOKEN_TTL + leeway (300 + 30 s); after that it blocks nothing.
    "REVOCATION_TTL_SECONDS": 900,
}


def auth_setting(name: str):
    user = getattr(settings, "TICKETING_AUTH", {})
    value = user.get(name, DEFAULTS[name])
    if name == "JWKS_URL" and not value:
        raise ImproperlyConfigured("TICKETING_AUTH['JWKS_URL'] is required")
    return value
