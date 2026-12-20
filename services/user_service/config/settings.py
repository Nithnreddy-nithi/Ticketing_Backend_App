"""User Service settings.

The User Service is the only service that knows passwords, stores users and
holds private signing keys. Everything else trusts it only through the public
keys it publishes (JWKS).
"""

from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from ticketing_common.env import env, env_bool, env_int, env_list

BASE_DIR = Path(__file__).resolve().parent.parent

SERVICE_NAME = env("SERVICE_NAME", "user-service")
DEBUG = env_bool("DJANGO_DEBUG", False)

_DEV_SECRET = "dev-insecure-user-service-secret"
_DEV_FERNET = "tcX7S3Xyl6G-V8SN0HPlTkac2yexK-bz3KnrQ7CzCoE="
SECRET_KEY = env("DJANGO_SECRET_KEY", _DEV_SECRET)
# Fernet key used to encrypt RSA private keys at rest in the database.
SIGNING_KEY_ENCRYPTION_KEY = env("SIGNING_KEY_ENCRYPTION_KEY", _DEV_FERNET)
if not DEBUG and (SECRET_KEY == _DEV_SECRET or SIGNING_KEY_ENCRYPTION_KEY == _DEV_FERNET):
    raise ImproperlyConfigured("Production run with development secrets: set real values")

ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,user-service")

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",  # password hashing/validators + AbstractBaseUser
    "rest_framework",
    "accounts",  # Phase 3: users, roles, account management
    "tokens",  # Phase 4: signing keys, JWT, refresh tokens, JWKS
    "ticketing_events",  # Phase 7: outbox_messages / processed_messages tables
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
        "NAME": env("DB_NAME", "users_db"),
        "USER": env("DB_USER", "user_svc"),
        "PASSWORD": env("DB_PASSWORD", "user_svc_pw"),
        "HOST": env("DB_HOST", "localhost"),
        "PORT": env_int("DB_PORT", 5432),
        "CONN_MAX_AGE": env_int("DB_CONN_MAX_AGE", 60),
        "CONN_HEALTH_CHECKS": True,
    }
}

REDIS_URL = env("REDIS_URL", "redis://localhost:6379/0")
RABBITMQ_URL = env("RABBITMQ_URL", "amqp://ticketing:ticketing_pw@localhost:5672/")

# Redis backs rate limiting and the refresh-replay window. Both fail OPEN
# (see accounts/throttling.py), so Redis is optional for readiness.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
        "KEY_PREFIX": "user",
        "OPTIONS": {"socket_connect_timeout": 1, "socket_timeout": 1},
    }
}

HEALTH_CHECKS = {"database": "critical", "redis": "optional", "rabbitmq": "optional"}

# Phase 7: domain events. This service PRODUCES to the user.events exchange.
# RabbitMQ stays optional for the API: events wait in the outbox while it's down.
TICKETING_EVENTS = {"PRODUCER": "user-service", "EXCHANGE": "user.events"}

# ------------------------------------------------------------------ auth
AUTH_USER_MODEL = "accounts.User"

# First entry hashes new passwords; the others can still VERIFY old hashes,
# and Django transparently re-hashes with Argon2id on the next login.
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
     "OPTIONS": {"user_attributes": ("email", "full_name")}},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
     "OPTIONS": {"min_length": 10}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

AUTHENTICATION_BACKENDS = ["django.contrib.auth.backends.ModelBackend"]

# ------------------------------------------------------------------ tokens
JWT_ISSUER = env("JWT_ISSUER", "ticketing-user-service")
JWT_AUDIENCE = env("JWT_AUDIENCE", "ticketing-api")
JWT_ALGORITHM = "RS256"
JWT_LEEWAY_SECONDS = 30
ACCESS_TOKEN_TTL_SECONDS = env_int("ACCESS_TOKEN_TTL_SECONDS", 300)
REFRESH_TOKEN_TTL_SECONDS = env_int("REFRESH_TOKEN_TTL_SECONDS", 14 * 24 * 3600)
# Two tabs refreshing with the same token at once is legitimate, not theft.
REFRESH_REUSE_GRACE_SECONDS = env_int("REFRESH_REUSE_GRACE_SECONDS", 10)
# How long verifiers may cache the JWKS. Key activation must wait at least
# this long after a key is published (keys.activate_next_key enforces it).
JWKS_MAX_AGE_SECONDS = env_int("JWKS_MAX_AGE_SECONDS", 300)
RSA_KEY_SIZE = 2048

# ------------------------------------------------------------------ DRF
REST_FRAMEWORK = {
    "EXCEPTION_HANDLER": "ticketing_common.errors.api_exception_handler",
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser"],
    "DEFAULT_AUTHENTICATION_CLASSES": ["tokens.authentication.JWTAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.LimitOffsetPagination",
    "PAGE_SIZE": 50,
    "DEFAULT_THROTTLE_RATES": {
        "login": env("THROTTLE_LOGIN", "10/min"),
        "register": env("THROTTLE_REGISTER", "5/min"),
        "refresh": env("THROTTLE_REFRESH", "30/min"),
    },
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
