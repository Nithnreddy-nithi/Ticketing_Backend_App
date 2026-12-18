"""Liveness and readiness endpoints.

/health/live  -> "is this process able to answer?"  Never touches dependencies.
                 Used by Docker/K8s to decide whether to RESTART the container.
/health/ready -> "should this instance receive traffic?"  Checks dependencies.
                 Used by load balancers to decide whether to ROUTE to it.

Mixing the two is a classic outage amplifier: if liveness checked the database,
a 30-second DB blip would make the orchestrator restart every replica at once.

Each service declares its dependencies in settings:

    HEALTH_CHECKS = {"database": "critical", "redis": "optional", "rabbitmq": "optional"}

A failing *critical* check makes readiness 503. A failing *optional* one only
reports "degraded" (200), because the service can still do useful work.
"""

import socket
import time
import urllib.request
from urllib.parse import urlparse

from django.conf import settings
from django.db import connections
from django.http import JsonResponse
from django.urls import path
from django.views.decorators.http import require_GET

TIMEOUT_SECONDS = 2.0


def check_database():
    for alias in connections:
        with connections[alias].cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()


def check_redis():
    import redis  # imported lazily: not every service installs redis

    client = redis.Redis.from_url(
        settings.REDIS_URL, socket_connect_timeout=TIMEOUT_SECONDS, socket_timeout=TIMEOUT_SECONDS
    )
    try:
        client.ping()
    finally:
        client.close()


def check_rabbitmq():
    # A TCP connect is enough for readiness; an AMQP handshake arrives with
    # the real client library in Phase 7.
    url = urlparse(settings.RABBITMQ_URL)
    with socket.create_connection((url.hostname, url.port or 5672), timeout=TIMEOUT_SECONDS):
        pass


def check_elasticsearch():
    url = settings.ELASTICSEARCH_URL.rstrip("/") + "/_cluster/health"
    with urllib.request.urlopen(url, timeout=TIMEOUT_SECONDS) as resp:  # noqa: S310 (internal URL)
        import json

        body = json.loads(resp.read())
    if body.get("status") == "red":
        raise RuntimeError("cluster status red")


CHECKS = {
    "database": check_database,
    "redis": check_redis,
    "rabbitmq": check_rabbitmq,
    "elasticsearch": check_elasticsearch,
}


def run_checks():
    results, ready, degraded = {}, True, False
    for name, level in getattr(settings, "HEALTH_CHECKS", {"database": "critical"}).items():
        critical = level == "critical"
        started = time.perf_counter()
        try:
            CHECKS[name]()
            results[name] = {"status": "up", "critical": critical}
        except Exception as exc:  # noqa: BLE001 - any failure means "down"
            # Only the exception class: messages can contain hostnames/credentials.
            results[name] = {"status": "down", "critical": critical, "error": type(exc).__name__}
            if critical:
                ready = False
            else:
                degraded = True
        results[name]["latency_ms"] = round((time.perf_counter() - started) * 1000, 1)
    overall = "unavailable" if not ready else ("degraded" if degraded else "ok")
    return ready, overall, results


@require_GET
def live(request):
    return JsonResponse({"status": "ok", "service": settings.SERVICE_NAME})


@require_GET
def ready(request):
    is_ready, overall, results = run_checks()
    return JsonResponse(
        {"status": overall, "service": settings.SERVICE_NAME, "checks": results},
        status=200 if is_ready else 503,
    )


urlpatterns = [
    path("health/live", live, name="health-live"),
    path("health/ready", ready, name="health-ready"),
]
