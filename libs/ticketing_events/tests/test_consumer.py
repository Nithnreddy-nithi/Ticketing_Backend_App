"""Consumer: dedupe, ack-after-commit, retries, dead-letter queue. Real RabbitMQ."""

import json
import uuid

import pytest
from django.db import transaction

from ticketing_events.consumer import Consumer, PoisonMessage, parse, process
from ticketing_events.models import ProcessedMessage
from ticketing_events.outbox import build_envelope
from ticketing_events.topology import DELIVERY_LIMIT

from .conftest import TEST_DLQ, TEST_QUEUE, run_consumer_for


def envelope(event_type="test.thing", **payload):
    return build_envelope(event_id=uuid.uuid4(), event_type=event_type, aggregate_type="thing",
                          aggregate_id="a1", aggregate_version=1, payload=payload or {"n": 1})


# ------------------------------------------------------------------ process(): no broker needed
@pytest.mark.django_db
def test_duplicate_delivery_runs_the_handler_once():
    calls = []
    handlers = {"test.thing": calls.append}
    env = envelope()
    assert process(env, queue="q", handlers=handlers) == "handled"
    assert process(env, queue="q", handlers=handlers) == "duplicate"   # same event_id again
    assert len(calls) == 1
    assert ProcessedMessage.objects.filter(event_id=env["event_id"]).count() == 1


@pytest.mark.django_db
def test_unknown_event_type_is_ignored_tolerant_reader():
    assert process(envelope("something.new"), queue="q", handlers={}) == "ignored"


@pytest.mark.django_db
def test_failed_handler_leaves_no_trace_so_the_retry_runs_it_again():
    """Handler error → the transaction rolls back, INCLUDING the dedupe row.
    Otherwise the retry would be wrongly skipped as a 'duplicate'."""
    attempts = {"n": 0}

    def flaky(env):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise ConnectionError("downstream hiccup")

    env = envelope()
    with pytest.raises(ConnectionError):
        process(env, queue="q", handlers={"test.thing": flaky})
    assert not ProcessedMessage.objects.filter(event_id=env["event_id"]).exists()
    assert process(env, queue="q", handlers={"test.thing": flaky}) == "handled"
    assert attempts["n"] == 2


@pytest.mark.django_db
def test_handler_db_writes_and_dedupe_row_commit_together():
    def handler(env):
        ProcessedMessage.objects.create(event_id=uuid.uuid4(), queue="side-effect", event_type="x")
        raise ValueError("fails after writing")

    env = envelope()
    with pytest.raises(ValueError):
        process(env, queue="q", handlers={"test.thing": handler})
    assert not ProcessedMessage.objects.filter(queue="side-effect").exists()   # side effect rolled back too


@pytest.mark.parametrize("body", [b"not json", b'{"event_type": "x"}', b'{"event_id": "nope", "event_type": "x", "payload": {}}'])
def test_unparseable_messages_are_poison(body):
    with pytest.raises(PoisonMessage):
        parse(body)


# ------------------------------------------------------------------ real broker
@pytest.mark.django_db(transaction=True)
def test_end_to_end_consumer_handles_acks_and_dedupes(queue):
    seen = []
    env = envelope("test.e2e", hello="world")
    body = json.dumps(env).encode()
    queue.publish_raw(body, routing_key="test.e2e")
    queue.publish_raw(body, routing_key="test.e2e")          # the same event delivered twice
    run_consumer_for(Consumer(TEST_QUEUE, {"test.e2e": seen.append}), seconds=1.5)
    assert [e["payload"] for e in seen] == [{"hello": "world"}]   # handled once
    assert queue.drain(wait=0.3) == []                             # both copies acked
    assert queue.drain(TEST_DLQ, wait=0.3) == []


@pytest.mark.django_db(transaction=True)
def test_poison_message_goes_straight_to_the_dead_letter_queue(queue):
    queue.publish_raw(b"this is not json", routing_key="test.poison")
    run_consumer_for(Consumer(TEST_QUEUE, {}), seconds=1.0)
    assert queue.drain(wait=0.3) == []
    method, props, body = queue.channel.basic_get(TEST_DLQ, auto_ack=True)
    assert body == b"this is not json"
    assert props.headers["x-death"][0]["reason"] == "rejected"


@pytest.mark.django_db(transaction=True)
def test_always_failing_handler_is_dead_lettered_after_the_delivery_limit(queue):
    calls = {"n": 0}

    def broken(env):
        calls["n"] += 1
        raise RuntimeError("bug in handler")

    env = envelope("test.broken")
    queue.publish_raw(json.dumps(env).encode(), routing_key="test.broken")
    run_consumer_for(Consumer(TEST_QUEUE, {"test.broken": broken}), seconds=3.0)
    # 1 first delivery + DELIVERY_LIMIT redeliveries, then RabbitMQ dead-letters it
    assert calls["n"] == DELIVERY_LIMIT + 1
    dead = queue.drain(TEST_DLQ, wait=1.0)
    assert [b["event_id"] for _, b in dead] == [env["event_id"]]
    assert not ProcessedMessage.objects.filter(event_id=env["event_id"]).exists()


# ------------------------------------------------------------------ Phase 8: transient errors
@pytest.mark.django_db(transaction=True)
def test_transient_errors_retry_in_place_and_never_dead_letter(queue):
    """A dependency outage (TransientError) longer than the delivery limit must
    NOT push a good message into the DLQ. 8 failures > DELIVERY_LIMIT (5)."""
    from ticketing_events.consumer import TransientError

    calls = {"n": 0}

    def flaky(env):
        calls["n"] += 1
        if calls["n"] <= 8:
            raise TransientError("elasticsearch down")

    env = envelope("test.flaky")
    queue.publish_raw(json.dumps(env).encode(), routing_key="test.flaky")
    run_consumer_for(Consumer(TEST_QUEUE, {"test.flaky": flaky}, transient_backoff=0.02,
                              transient_max_backoff=0.05), seconds=2.0)
    assert calls["n"] == 9                                    # 8 transient failures, then success
    assert queue.drain(TEST_DLQ, wait=0.3) == []              # nothing dead-lettered
    assert queue.drain(wait=0.3) == []                        # acked
    assert ProcessedMessage.objects.filter(event_id=env["event_id"]).count() == 1


def test_consumers_config_supports_several_queues(settings):
    from ticketing_events.consumer import consumer_from_settings, consumers_config

    settings.TICKETING_EVENTS = {"CONSUMERS": {"a.q": {"x.y": "builtins.print"}, "b.q": {}}}
    assert set(consumers_config()) == {"a.q", "b.q"}
    assert consumer_from_settings("a.q").queue == "a.q"
    with pytest.raises(ValueError, match="pass --queue"):
        consumer_from_settings()
    settings.TICKETING_EVENTS = {"CONSUMER_QUEUE": "only.q", "HANDLERS": {}}
    assert consumer_from_settings().queue == "only.q"          # single-queue shorthand still works
