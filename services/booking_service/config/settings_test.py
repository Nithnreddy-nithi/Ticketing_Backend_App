"""Test settings: development defaults plus test-only overrides."""

import os

os.environ.setdefault("DJANGO_DEBUG", "true")

from .settings import *  # noqa: E402,F403

# No Redis, no User Service in unit tests: keys are injected with
# ticketing_auth.testing.install_test_keys() (see tests/conftest.py).
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
TICKETING_AUTH = {**TICKETING_AUTH, "JWKS_URL": "http://127.0.0.1:1/unreachable-in-tests"}
