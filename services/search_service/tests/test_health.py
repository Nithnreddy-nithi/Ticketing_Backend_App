import pytest
from ticketing_common import health


def test_live_never_touches_dependencies(client, monkeypatch):
    # Liveness must answer even if every dependency is down.
    def boom():
        raise AssertionError("liveness must not run checks")

    monkeypatch.setattr(health, "run_checks", boom)
    resp = client.get("/health/live")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    assert resp["X-Request-ID"]


@pytest.mark.django_db
def test_ready_ok_when_database_up_and_optional_deps_reported(client, settings):
    settings.HEALTH_CHECKS = {"database": "critical"}
    resp = client.get("/health/ready")
    assert resp.status_code == 200
    assert resp.json()["checks"]["database"]["status"] == "up"


@pytest.mark.django_db
def test_ready_degraded_but_200_when_optional_dependency_down(client, settings):
    settings.HEALTH_CHECKS = {"database": "critical", "rabbitmq": "optional"}
    settings.RABBITMQ_URL = "amqp://x:y@127.0.0.1:1/"  # nothing listens on port 1
    resp = client.get("/health/ready")
    body = resp.json()
    assert resp.status_code == 200
    assert body["status"] == "degraded"
    assert body["checks"]["rabbitmq"]["status"] == "down"


@pytest.mark.django_db
def test_ready_503_when_critical_dependency_down(client, settings):
    settings.HEALTH_CHECKS = {"database": "critical", "rabbitmq": "critical"}
    settings.RABBITMQ_URL = "amqp://x:y@127.0.0.1:1/"
    resp = client.get("/health/ready")
    assert resp.status_code == 503
    assert resp.json()["status"] == "unavailable"


def test_request_id_is_propagated_when_valid_and_replaced_when_malicious(client):
    assert client.get("/health/live", HTTP_X_REQUEST_ID="abc-123")["X-Request-ID"] == "abc-123"
    injected = client.get("/health/live", HTTP_X_REQUEST_ID="bad\nINFO fake log line")
    assert injected["X-Request-ID"] != "bad\nINFO fake log line"
    assert len(injected["X-Request-ID"]) == 32


@pytest.mark.django_db
def test_search_is_not_ready_without_elasticsearch(client, settings):
    settings.HEALTH_CHECKS = {"database": "critical", "elasticsearch": "critical"}
    settings.ELASTICSEARCH_URL = "http://127.0.0.1:1"
    resp = client.get("/health/ready")
    assert resp.status_code == 503
    assert resp.json()["checks"]["elasticsearch"]["status"] == "down"
