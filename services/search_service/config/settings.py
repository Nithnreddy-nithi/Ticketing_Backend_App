"""Search Service settings (Phase 2 skeleton: health, errors, request IDs).

Domain apps arrive in Phase 8, JWT verification via ticketing_auth (Phase 5).
"""

from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from ticketing_common.env import env, env_bool, env_int, env_list

BASE_DIR = Path(__file__).resolve().parent.parent

SERVICE_NAME = env("SERVICE_NAME", "search-service")
DEBUG = env_bool("DJANGO_DEBUG", False)
SECRET_KEY = env("DJANGO_SECRET_KEY", "dev-insecure-search-service-secret")
if not DEBUG and SECRET_KEY.startswith("dev-insecure"):
    raise ImproperlyConfigured("Set DJANGO_SECRET_KEY when DJANGO_DEBUG is false")

ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,search-service")

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "rest_framework",
]

MIDDLEWARE = [
    "ticketing_common.request_id.RequestIDMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.common.CommonMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": env("DB_NAME", "search_db"),
        "USER": env("DB_USER", "search_svc"),
        "PASSWORD": env("DB_PASSWORD", "search_svc_pw"),
        "HOST": env("DB_HOST", "localhost"),
        "PORT": env_int("DB_PORT", 5432),
        "CONN_MAX_AGE": env_int("DB_CONN_MAX_AGE", 60),
        "CONN_HEALTH_CHECKS": True,
    }
}

REDIS_URL = env("REDIS_URL", "redis://localhost:6379/0")
RABBITMQ_URL = env("RABBITMQ_URL", "amqp://ticketing:ticketing_pw@localhost:5672/")

# Redis: shared last-good JWKS (so a fresh container can authenticate while the
# User Service is down) and per-user revocation cut-offs.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
        "KEY_PREFIX": SERVICE_NAME,
        "OPTIONS": {"socket_connect_timeout": 1, "socket_timeout": 1},
    }
}

# Decentralised JWT verification (Phase 5). Must match the User Service's
# JWT_ISSUER / JWT_AUDIENCE. Everything else uses ticketing_auth defaults.
TICKETING_AUTH = {
    "JWKS_URL": env("JWKS_URL", "http://localhost:8001/.well-known/jwks.json"),
    "ISSUER": env("JWT_ISSUER", "ticketing-user-service"),
    "AUDIENCE": env("JWT_AUDIENCE", "ticketing-api"),
}

ELASTICSEARCH_URL = env("ELASTICSEARCH_URL", "http://localhost:9200")

# Without Elasticsearch this service cannot answer a single search: critical.
HEALTH_CHECKS = {
    "database": "critical",
    "elasticsearch": "critical",
    "redis": "optional",
    "rabbitmq": "optional",
}


# Phase 7: domain events. Consumes revocations so a revoked user's old tokens
# are rejected here within about a second (not after up to 5 minutes).
TICKETING_EVENTS = {
    "PRODUCER": "search-service",
    "EXCHANGE": "",
    "CONSUMER_QUEUE": "search-service.user-events",
    "HANDLERS": {"user.tokens_revoked": "ticketing_auth.events.handle_tokens_revoked"},
}

REST_FRAMEWORK = {
    "EXCEPTION_HANDLER": "ticketing_common.errors.api_exception_handler",
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_AUTHENTICATION_CLASSES": ["ticketing_auth.authentication.JWTAuthentication"],
    # Secure by default: every endpoint requires a token unless the view
    # explicitly opts out with AllowAny (e.g. public search, availability).
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "UNAUTHENTICATED_USER": None,
}

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", "INFO")},
    # pika logs every socket step at INFO; keep only its warnings and errors.
    "loggers": {"pika": {"level": "WARNING"}},
}
