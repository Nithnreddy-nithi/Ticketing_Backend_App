"""Search Service settings (Phase 2 skeleton: health, errors, request IDs).

Domain apps arrive in Phase 8, JWT verification in Phase 5.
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

ELASTICSEARCH_URL = env("ELASTICSEARCH_URL", "http://localhost:9200")

# Without Elasticsearch this service cannot answer a single search: critical.
HEALTH_CHECKS = {
    "database": "critical",
    "elasticsearch": "critical",
    "redis": "optional",
    "rabbitmq": "optional",
}

REST_FRAMEWORK = {
    "EXCEPTION_HANDLER": "ticketing_common.errors.api_exception_handler",
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_AUTHENTICATION_CLASSES": [],  # Phase 5: decentralised JWT verification
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.AllowAny"],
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
}
