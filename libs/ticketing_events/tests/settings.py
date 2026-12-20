"""Minimal Django project for the library's own tests: real PostgreSQL + real RabbitMQ."""

import os

SECRET_KEY = "events-lib-tests"
USE_TZ = True
INSTALLED_APPS = ["django.contrib.contenttypes", "ticketing_events"]
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("DB_NAME", "events_lib"),
        "USER": os.environ.get("DB_USER", "postgres"),
        "PASSWORD": os.environ.get("DB_PASSWORD", ""),
        "HOST": os.environ.get("DB_HOST", "localhost"),
        "PORT": os.environ.get("DB_PORT", "5432"),
    }
}
RABBITMQ_URL = os.environ.get("RABBITMQ_URL", "amqp://ticketing:ticketing_pw@localhost:5672/%2F")
TICKETING_EVENTS = {"PRODUCER": "lib-tests", "EXCHANGE": "event.events"}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
