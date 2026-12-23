"""Projection handlers against the real PostgreSQL test DB and a fake Elasticsearch.

These pin the ordering rules: stale messages are ignored, a cancel that
arrives BEFORE its publish wins, event updates fan out to every show."""

import pytest
from elastic_transport import ConnectionError as TransportConnectionError
from ticketing_events.consumer import TransientError, process
from ticketing_events.models import ProcessedMessage

from catalog import handlers
from catalog.models import EventProjection, ShowProjection

pytestmark = pytest.mark.django_db
QUEUE = "search-service.event-events"
HANDLERS = {
    "show.published": handlers.handle_show_published,
    "show.cancelled": handlers.handle_show_cancelled,
    "event.published": handlers.handle_event_changed,
    "event.updated": handlers.handle_event_changed,
    "event.cancelled": handlers.handle_event_cancelled,
}


def run(envelope):
    return process(envelope, queue=QUEUE, handlers=HANDLERS)


def test_show_published_creates_projection_and_document(fake_es, catalogue, make_envelope):
    sid = catalogue.show_ids[0]
    assert run(make_envelope("show.published", sid, 2, catalogue.show_payload(sid))) == "handled"
    row = ShowProjection.objects.get(pk=sid)
    assert row.version == 2 and row.status == "published" and "layout" not in row.data
    assert fake_es.docs[sid]["title"] == "Coldplay: Music of the Spheres"
    assert fake_es.indices.created[0]["index"] == "shows_v1"        # index bootstrapped on first write
    assert EventProjection.objects.get(pk=catalogue.event_id).version == 0   # placeholder only


def test_redelivered_message_is_a_duplicate_and_writes_nothing(fake_es, catalogue, make_envelope):
    sid = catalogue.show_ids[0]
    env = make_envelope("show.published", sid, 2, catalogue.show_payload(sid))
    assert run(env) == "handled"
    assert run(env) == "duplicate"
    assert len(fake_es.calls) == 1


def test_older_show_version_is_ignored(fake_es, catalogue, make_envelope):
    sid = catalogue.show_ids[0]
    run(make_envelope("show.published", sid, 5, catalogue.show_payload(sid, title="v5")))
    run(make_envelope("show.published", sid, 3, catalogue.show_payload(sid, title="v3")))   # late arrival
    assert ShowProjection.objects.get(pk=sid).version == 5
    assert fake_es.docs[sid]["title"] == "v5"
    assert fake_es.calls == [("index", sid, 5)]


def test_cancel_arriving_before_publish_wins(fake_es, catalogue, make_envelope):
    sid = catalogue.show_ids[0]
    run(make_envelope("show.cancelled", sid, 3, {"show_id": sid, "event_id": catalogue.event_id}))
    run(make_envelope("show.published", sid, 2, catalogue.show_payload(sid)))   # older, arrives late
    row = ShowProjection.objects.get(pk=sid)
    assert (row.version, row.status) == (3, "cancelled")
    assert sid not in fake_es.docs


def test_event_updated_reindexes_every_published_show(fake_es, catalogue, make_envelope):
    for sid in catalogue.show_ids:
        run(make_envelope("show.published", sid, 2, catalogue.show_payload(sid, event_version=1)))
    run(make_envelope("event.updated", catalogue.event_id, 4, catalogue.event_payload(title="Coldplay LIVE")))
    for sid in catalogue.show_ids:
        assert fake_es.docs[sid]["title"] == "Coldplay LIVE"
        assert fake_es.docs[sid]["event_version"] == 4
    assert EventProjection.objects.get(pk=catalogue.event_id).description == "Updated text"


def test_show_published_after_newer_event_update_keeps_newer_title(fake_es, catalogue, make_envelope):
    """Cross-aggregate ordering: event.updated (v4) is processed first, then a
    show.published that carries a STALE copy of the event (v1)."""
    sid = catalogue.show_ids[0]
    run(make_envelope("event.updated", catalogue.event_id, 4, catalogue.event_payload(title="New title")))
    run(make_envelope("show.published", sid, 2, catalogue.show_payload(sid, event_version=1, title="Old title")))
    assert fake_es.docs[sid]["title"] == "New title"


def test_stale_event_update_is_ignored(fake_es, catalogue, make_envelope):
    run(make_envelope("event.updated", catalogue.event_id, 4, catalogue.event_payload(title="v4")))
    run(make_envelope("event.updated", catalogue.event_id, 3, catalogue.event_payload(title="v3")))
    assert EventProjection.objects.get(pk=catalogue.event_id).title == "v4"


def test_event_cancelled_removes_all_shows_using_their_versions(fake_es, catalogue, make_envelope):
    a, b = catalogue.show_ids
    run(make_envelope("show.published", a, 2, catalogue.show_payload(a)))
    run(make_envelope("show.published", b, 2, catalogue.show_payload(b)))
    payload = {**catalogue.event_payload(status="cancelled"),
               "show_ids": [a, b], "shows": [{"show_id": a, "version": 3}, {"show_id": b, "version": 3}]}
    run(make_envelope("event.cancelled", catalogue.event_id, 5, payload))
    assert fake_es.docs == {}
    assert set(ShowProjection.objects.values_list("status", "version")) == {("cancelled", 3)}
    # A late show.published v2 must not resurrect a cancelled show.
    run(make_envelope("show.published", a, 2, catalogue.show_payload(a)))
    assert a not in fake_es.docs


def test_event_cancelled_old_format_without_versions_still_works(fake_es, catalogue, make_envelope):
    a = catalogue.show_ids[0]
    run(make_envelope("show.published", a, 2, catalogue.show_payload(a)))
    run(make_envelope("event.cancelled", catalogue.event_id, 5, {**catalogue.event_payload(), "show_ids": [a]}))
    assert a not in fake_es.docs and ShowProjection.objects.get(pk=a).version == 3


def test_elasticsearch_outage_becomes_transient_error_and_rolls_back(fake_es, catalogue, make_envelope):
    sid = catalogue.show_ids[0]
    env = make_envelope("show.published", sid, 2, catalogue.show_payload(sid))
    fake_es.fail_with = TransportConnectionError("connection refused")
    with pytest.raises(TransientError):
        run(env)
    # Whole transaction rolled back: no projection change, no dedupe row → retry will do the work.
    assert not ShowProjection.objects.filter(pk=sid, version=2).exists()
    assert not ProcessedMessage.objects.filter(event_id=env["event_id"]).exists()
    fake_es.fail_with = None
    assert run(env) == "handled" and sid in fake_es.docs


def test_bug_type_errors_are_not_transient(fake_es, catalogue, make_envelope):
    sid = catalogue.show_ids[0]
    bad = catalogue.show_payload(sid)
    bad["prices"] = [{"category_code": "GOLD", "amount": "not-a-number", "currency": "INR"}]
    with pytest.raises(Exception) as info:
        run(make_envelope("show.published", sid, 2, bad))
    assert not isinstance(info.value, TransientError)
