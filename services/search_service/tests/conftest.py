import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

from ticketing_auth.jwks import set_jwks_client
from ticketing_auth.testing import install_test_keys, make_token


@pytest.fixture(autouse=True)
def test_keys():
    """Every test runs with throwaway RSA keys preloaded: no User Service, no network."""
    cache.clear()
    client = install_test_keys()
    yield client
    set_jwks_client(None)
    cache.clear()


@pytest.fixture
def client_as():
    def _client(role="customer", **claims):
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {make_token(role=role, **claims)}")
        return c

    return _client


# ---------------------------------------------------------------- Phase 8 helpers
import uuid  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402


class FakeIndices:
    def __init__(self):
        self.created = []

    def exists_alias(self, name):
        return bool(self.created)

    def create(self, index, settings, mappings, aliases):
        self.created.append({"index": index, "settings": settings, "mappings": mappings, "aliases": aliases})


class FakeES:
    """In-memory stand-in for the few Elasticsearch calls the projections make.
    Records every write so tests can assert WHAT reached the index and in which order."""

    def __init__(self):
        self.docs, self.calls, self.indices = {}, [], FakeIndices()
        self.fail_with = None          # set to an exception to simulate an outage

    def _maybe_fail(self):
        if self.fail_with is not None:
            raise self.fail_with

    def options(self, **kwargs):
        return self

    def index(self, index, id, document):
        self._maybe_fail()
        self.calls.append(("index", id, document["version"]))
        self.docs[id] = document

    def delete(self, index, id):
        self._maybe_fail()
        self.calls.append(("delete", id, None))
        self.docs.pop(id, None)

    def bulk(self, operations):
        self._maybe_fail()
        for action, doc in zip(operations[::2], operations[1::2]):
            self.calls.append(("bulk-index", action["index"]["_id"], doc["version"]))
            self.docs[action["index"]["_id"]] = doc
        return {"errors": False}


@pytest.fixture
def fake_es(monkeypatch):
    from catalog import projections

    es = FakeES()
    monkeypatch.setattr(projections, "get_client", lambda: es)
    monkeypatch.setattr(projections, "_index_ready", False)
    return es


def _future(days):
    return (datetime.now(timezone.utc) + timedelta(days=days)).replace(microsecond=0).isoformat()


@pytest.fixture
def make_envelope():
    """Builds envelopes shaped exactly like the Event Service's (docs/events.md)."""

    def _env(event_type, aggregate_id, version, payload):
        return {
            "event_id": str(uuid.uuid4()), "event_type": event_type,
            "aggregate_type": event_type.split(".")[0], "aggregate_id": str(aggregate_id),
            "aggregate_version": version, "occurred_at": datetime.now(timezone.utc).isoformat(),
            "producer": "event-service", "schema_version": 1, "correlation_id": "test", "payload": payload,
        }

    return _env


@pytest.fixture
def catalogue():
    """One event with two shows: payload builders with sensible defaults."""
    event_id, organizer_id = str(uuid.uuid4()), str(uuid.uuid4())
    show_ids = [str(uuid.uuid4()), str(uuid.uuid4())]

    def show_payload(show_id, event_version=1, title="Coldplay: Music of the Spheres", city="Bengaluru",
                     days=30, amounts=("4500.00", "1500.00")):
        return {
            "show_id": show_id, "event_id": event_id, "organizer_id": organizer_id,
            "event": {"title": title, "performer": "Coldplay", "description": "World touring stadium show",
                      "category": "music", "version": event_version},
            "venue": {"id": str(uuid.uuid4()), "name": "Chinnaswamy Stadium", "city": city,
                      "latitude": "12.978800", "longitude": "77.599600", "capacity": 40000},
            "starts_at": _future(days), "ends_at": _future(days + 1), "high_demand": True,
            "prices": [{"category_code": code, "amount": amt, "currency": "INR"}
                       for code, amt in zip(("GOLD", "SILVER"), amounts)],
            "layout": {"sections": ["huge", "not for search"]},
        }

    def event_payload(title="Coldplay: Music of the Spheres", status="published"):
        return {"event_id": event_id, "organizer_id": organizer_id, "title": title, "description": "Updated text",
                "performer": "Coldplay", "category": {"id": str(uuid.uuid4()), "slug": "music", "name": "Music"},
                "status": status, "published_at": _future(-1)}

    class C:
        pass

    c = C()
    c.event_id, c.show_ids, c.show_payload, c.event_payload = event_id, show_ids, show_payload, event_payload
    return c
