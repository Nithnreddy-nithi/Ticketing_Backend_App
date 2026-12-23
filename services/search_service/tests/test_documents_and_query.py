"""Pure functions: document building and query DSL. No database, no Elasticsearch."""

import uuid

import pytest

from catalog.documents import show_document
from catalog.models import EventProjection, ShowProjection
from catalog.query import build_search, hit_to_result
from catalog.serializers import SearchParamsSerializer


def _show(payload, version=3):
    return ShowProjection(show_id=payload["show_id"], event_id=payload["event_id"], version=version,
                          status="published", data=payload)


def test_document_has_precomputed_prices_location_and_no_layout(catalogue):
    p = catalogue.show_payload(catalogue.show_ids[0])
    doc = show_document(_show(p), None)
    assert doc["min_price"] == 1500.0 and doc["max_price"] == 4500.0 and doc["currency"] == "INR"
    assert doc["location"] == {"lat": 12.9788, "lon": 77.5996}
    assert doc["version"] == 3 and doc["event_version"] == 1
    assert doc["title"] == "Coldplay: Music of the Spheres"
    assert "layout" not in doc


def test_document_takes_event_fields_from_the_newer_source(catalogue):
    p = catalogue.show_payload(catalogue.show_ids[0], event_version=2, title="Title inside show message")
    older = EventProjection(event_id=uuid.UUID(catalogue.event_id), version=1, title="Old projection title")
    newer = EventProjection(event_id=uuid.UUID(catalogue.event_id), version=5, title="New projection title")
    assert show_document(_show(p), older)["title"] == "Title inside show message"
    assert show_document(_show(p), newer)["title"] == "New projection title"
    assert show_document(_show(p), newer)["event_version"] == 5


def test_document_without_coordinates_has_no_location(catalogue):
    p = catalogue.show_payload(catalogue.show_ids[0])
    p["venue"]["latitude"] = None
    assert "location" not in show_document(_show(p), None)


def test_query_with_text_scores_and_filters():
    body = build_search(q="coldply", city="bengaluru", category="music", limit=10, offset=20)
    mm = body["query"]["bool"]["must"][0]["multi_match"]
    assert mm["query"] == "coldply" and mm["fuzziness"] == "AUTO" and mm["fields"][0] == "title^3"
    filters = body["query"]["bool"]["filter"]
    assert {"range": {"starts_at": {"gte": "now/m"}}} in filters
    assert {"term": {"venue.city": "bengaluru"}} in filters
    assert {"term": {"category": "music"}} in filters
    assert body["sort"][0] == "_score" and body["from"] == 20 and body["size"] == 10


def test_query_without_text_browses_by_date():
    body = build_search(q=None, city=None, category=None, limit=20, offset=0)
    assert body["query"]["bool"]["must"] == [{"match_all": {}}]
    assert body["sort"] == [{"starts_at": "asc"}, {"show_id": "asc"}]
    assert len(body["query"]["bool"]["filter"]) == 1


def test_hit_to_result_shapes_the_public_response():
    hit = {"_score": 2.5, "_source": {"show_id": "s", "event_id": "e", "title": "T", "venue": {"name": "V", "city": "C"},
                                      "min_price": 1500.0, "currency": "INR"}}
    r = hit_to_result(hit)
    assert r["price_from"] == 1500.0 and r["venue"] == {"name": "V", "city": "C"} and r["score"] == 2.5


@pytest.mark.parametrize("params, ok", [
    ({}, True),
    ({"limit": "100"}, True),
    ({"limit": "101"}, False),
    ({"limit": "0"}, False),
    ({"offset": "-1"}, False),
    ({"offset": "9990", "limit": "10"}, True),
    ({"offset": "9991", "limit": "10"}, False),     # past Elasticsearch's 10,000 result window
])
def test_search_params_validation(params, ok):
    assert SearchParamsSerializer(data=params).is_valid() is ok
