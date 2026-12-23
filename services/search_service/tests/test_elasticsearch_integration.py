"""Real Elasticsearch: mapping, analysers, fuzziness, filters, the full
message → projection → index → HTTP search path.

Skipped (not failed) when no Elasticsearch is reachable at ELASTICSEARCH_URL.
CI runs them against an elasticsearch:8.15.3 service container.
"""

import os
import uuid

import pytest
from django.test import override_settings
from elasticsearch import BadRequestError
from rest_framework.test import APIClient
from ticketing_events.consumer import process

from catalog import es as es_module
from catalog import handlers, projections

pytestmark = [pytest.mark.elasticsearch, pytest.mark.django_db]
HANDLERS = {"show.published": handlers.handle_show_published, "show.cancelled": handlers.handle_show_cancelled,
            "event.updated": handlers.handle_event_changed}


def _unavailable(reason):
    # CI sets REQUIRE_ELASTICSEARCH=1: a missing ES there is a broken pipeline,
    # and silently skipping would make the job green while testing nothing.
    if os.environ.get("REQUIRE_ELASTICSEARCH") == "1":
        pytest.fail(f"REQUIRE_ELASTICSEARCH=1 but {reason}")
    pytest.skip(reason)


@pytest.fixture
def live_es(monkeypatch):
    es_module.get_client.cache_clear()
    client = es_module.get_client()
    try:
        reachable = client.ping()
    except Exception:
        reachable = False
    if not reachable:
        _unavailable(f"Elasticsearch not reachable at {es_module.settings.ELASTICSEARCH_URL}")
    alias = f"shows_test_{uuid.uuid4().hex[:8]}"        # unique per test: no cross-test leakage
    with override_settings(SEARCH_INDEX_ALIAS=alias):
        monkeypatch.setattr(projections, "_index_ready", False)
        yield client
        client.options(ignore_status=404).indices.delete(index=f"{alias}_v1")
    es_module.get_client.cache_clear()


def _run(env):
    assert process(env, queue="search-service.event-events", handlers=HANDLERS) == "handled"


def _search(**params):
    es_module.get_client().indices.refresh(index=es_module.alias())   # make writes visible now (tests only)
    r = APIClient().get("/api/v1/search", params)
    assert r.status_code == 200, r.content
    return r.json()


def test_ensure_index_is_idempotent_and_mapping_is_strict(live_es):
    assert es_module.ensure_index() is True
    assert es_module.ensure_index() is False
    assert live_es.indices.get_alias(name=es_module.alias())
    with pytest.raises(BadRequestError) as info:
        live_es.index(index=es_module.alias(), id="x", document={"unexpected_field": 1})
    assert info.value.error == "strict_dynamic_mapping_exception"


def test_end_to_end_search(live_es, catalogue, make_envelope):
    blr, mum = catalogue.show_ids
    _run(make_envelope("show.published", blr, 2, catalogue.show_payload(blr, city="Bengaluru", days=10)))
    _run(make_envelope("show.published", mum, 2, catalogue.show_payload(mum, city="Mumbai", days=20)))

    # Typo tolerance (fuzziness AUTO) and the title boost.
    found = _search(q="coldply")
    assert found["count"] == 2 and found["results"][0]["title"].startswith("Coldplay")

    # Case-insensitive keyword filter thanks to the lowercase normalizer.
    assert [r["show_id"] for r in _search(city="BENGALURU")["results"]] == [blr]

    # English stemming in description: "tours" matches "touring".
    assert _search(q="tours")["count"] == 2

    # Browsing without q: soonest first.
    assert [r["show_id"] for r in _search()["results"]] == [blr, mum]

    # Event update re-renders every show document.
    _run(make_envelope("event.updated", catalogue.event_id, 4, catalogue.event_payload(title="Coldplay Live")))
    assert {r["title"] for r in _search(q="coldplay")["results"]} == {"Coldplay Live"}

    # Cancelled show disappears.
    _run(make_envelope("show.cancelled", mum, 3, {"show_id": mum, "event_id": catalogue.event_id}))
    assert [r["show_id"] for r in _search(q="coldplay")["results"]] == [blr]


def test_shows_in_the_past_are_not_returned(live_es, catalogue, make_envelope):
    sid = catalogue.show_ids[0]
    _run(make_envelope("show.published", sid, 2, catalogue.show_payload(sid, days=-2)))
    assert _search(q="coldplay")["count"] == 0
