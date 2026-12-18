"""Test settings: development defaults plus test-only overrides."""

import os

os.environ.setdefault("DJANGO_DEBUG", "true")

from .settings import *  # noqa: E402,F403

# In-process cache: tests must not depend on (or pollute) a shared Redis.
# Redis-failure behaviour is tested explicitly by injecting a broken cache.
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
