"""The HTTP layer of GET /api/v1/search, with Elasticsearch stubbed."""

import pytest
from elastic_transport import ConnectionError as TransportConnectionError
from rest_framework.test import APIClient

from catalog import views


class StubSearchES:
    def __init__(self, response=None, error=None):
        self.response, self.error, self.last = response, error, None

    def search(self, index, **body):
        self.last = {"index": index, **body}
        if self.error:
            raise self.error
        return self.response


RESPONSE = {"took": 3, "hits": {"total": {"value": 1}, "hits": [
    {"_score": 4.2, "_source": {"show_id": "s1", "event_id": "e1", "title": "Coldplay", "performer": "Coldplay",
                                "category": "music", "venue": {"name": "Chinnaswamy", "city": "Bengaluru"},
                                "starts_at": "2027-01-20T14:00:00+00:00", "min_price": 1500.0, "currency": "INR",
                                "high_demand": True}}]}}


def test_search_is_public_and_returns_results(monkeypatch):
    stub = StubSearchES(response=RESPONSE)
    monkeypatch.setattr(views, "get_client", lambda: stub)
    r = APIClient().get("/api/v1/search", {"q": "coldply", "city": "bengaluru"})   # no token
    assert r.status_code == 200
    assert r.json()["count"] == 1 and r.json()["results"][0]["price_from"] == 1500.0
    assert stub.last["index"] == "shows"            # always the alias, never shows_v1
    assert stub.last["query"]["bool"]["must"][0]["multi_match"]["query"] == "coldply"


def test_invalid_params_are_400_before_touching_elasticsearch(monkeypatch):
    stub = StubSearchES(response=RESPONSE)
    monkeypatch.setattr(views, "get_client", lambda: stub)
    r = APIClient().get("/api/v1/search", {"offset": "9999", "limit": "50"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "validation_error"
    assert stub.last is None


def test_elasticsearch_down_is_503_search_unavailable(monkeypatch):
    monkeypatch.setattr(views, "get_client", lambda: StubSearchES(error=TransportConnectionError("refused")))
    r = APIClient().get("/api/v1/search", {"q": "x"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "search_unavailable"
