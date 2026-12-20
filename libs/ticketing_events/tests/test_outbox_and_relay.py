"""Outbox write side + relay, against real PostgreSQL and RabbitMQ."""

import threading
import uuid

import pytest
from django.db import connection, transaction
from django.utils import timezone

from ticketing_events.models import OutboxMessage
from ticketing_events.outbox import OutboxMisuse, record_event
from ticketing_events.rabbit import ConfirmingPublisher, PublishError
from ticketing_events.relay import OutboxRelay, backoff_seconds


def _record(event_type="test.thing", version=1, **payload):
    with transaction.atomic():
        return record_event(event_type, aggregate_type="thing", aggregate_id=uuid.uuid4(),
                            aggregate_version=version, payload=payload or {"n": 1})


# ------------------------------------------------------------------ write side
@pytest.mark.django_db(transaction=True)   # = real autocommit, no wrapping test transaction
def test_record_event_refuses_to_run_outside_a_transaction():
    """Autocommit would commit the event SEPARATELY from the business change:
    exactly the dual write the outbox exists to prevent."""
    with pytest.raises(OutboxMisuse):
        record_event("test.thing", aggregate_type="t", aggregate_id="1", aggregate_version=1, payload={})
    assert OutboxMessage.objects.count() == 0


@pytest.mark.django_db
def test_rolled_back_business_change_leaves_no_event():
    before = OutboxMessage.objects.count()
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            record_event("test.thing", aggregate_type="t", aggregate_id="1", aggregate_version=1, payload={})
            raise RuntimeError("business rule failed after the event was recorded")
    assert OutboxMessage.objects.count() == before


@pytest.mark.django_db
def test_envelope_has_every_contract_field():
    msg = _record(version=7, title="Coldplay")
    env = msg.envelope
    assert set(env) == {"event_id", "event_type", "aggregate_type", "aggregate_id", "aggregate_version",
                        "occurred_at", "producer", "schema_version", "correlation_id", "payload"}
    assert env["event_id"] == str(msg.event_id)
    assert env["aggregate_version"] == 7 and env["producer"] == "lib-tests"
    assert env["payload"] == {"title": "Coldplay"}
    assert msg.exchange == "event.events" and msg.published_at is None


# ------------------------------------------------------------------ relay
@pytest.mark.django_db(transaction=True)
def test_relay_publishes_with_confirms_and_marks_rows(queue):
    msgs = [_record(version=i) for i in range(1, 4)]
    stats = OutboxRelay().run_once()
    assert stats == {"published": 3, "failed": 0}
    assert OutboxMessage.objects.filter(published_at__isnull=True).count() == 0
    received = queue.drain()
    assert [b["event_id"] for _, b in received] == [str(m.event_id) for m in msgs]   # insertion order
    props, body = received[0]
    assert props.delivery_mode == 2                     # persistent: survives a broker restart
    assert props.message_id == body["event_id"] and props.type == "test.thing"


@pytest.mark.django_db(transaction=True)
def test_nothing_to_publish_is_a_cheap_no_op(queue):
    assert OutboxRelay().run_once() == {"published": 0, "failed": 0}


@pytest.mark.django_db(transaction=True)
def test_broker_down_means_retry_later_not_lost(queue):
    class DownPublisher:
        def publish(self, **kw):
            raise PublishError("connection problem: AMQPConnectionError")

        def close(self):
            pass

    msgs = [_record(), _record()]
    stats = OutboxRelay(publisher=DownPublisher()).run_once()
    assert stats == {"published": 0, "failed": 1}         # stopped the batch at the first connection error
    first = OutboxMessage.objects.get(pk=msgs[0].pk)
    assert first.attempts == 1 and first.published_at is None
    assert first.available_at > timezone.now()            # backing off
    assert "connection problem" in first.last_error

    # Broker back; make the row due again and run a healthy relay: nothing was lost.
    OutboxMessage.objects.update(available_at=timezone.now())
    assert OutboxRelay().run_once() == {"published": 2, "failed": 0}
    assert len(queue.drain()) == 2


@pytest.mark.django_db(transaction=True)
def test_unroutable_message_is_detected_not_silently_dropped(queue):
    bad = _record(event_type="nobody.listens.to.this")
    good = _record(event_type="test.ok")
    stats = OutboxRelay().run_once()
    assert stats == {"published": 1, "failed": 1}          # one bad row doesn't block the others
    assert "unroutable" in OutboxMessage.objects.get(pk=bad.pk).last_error
    assert OutboxMessage.objects.get(pk=good.pk).published_at is not None


def test_backoff_grows_and_is_capped():
    assert [backoff_seconds(n) for n in (1, 2, 3, 4)] == [2, 4, 8, 16]
    assert backoff_seconds(30) == 300


@pytest.mark.django_db(transaction=True)
def test_two_relays_never_publish_the_same_row_skip_locked(queue):
    """Two relay processes at once: FOR UPDATE SKIP LOCKED makes each take
    DIFFERENT rows instead of both publishing everything (duplicates) or the
    second waiting for the first (no parallelism)."""
    msgs = [_record(version=i) for i in range(40)]
    barrier = threading.Barrier(2)
    results = []

    def relay():
        barrier.wait()
        results.append(OutboxRelay(publisher=ConfirmingPublisher(), batch_size=25).run_once()["published"])
        connection.close()

    threads = [threading.Thread(target=relay) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    OutboxRelay().run_once()   # whatever is left (if one relay took all 25 first)
    ids = [b["event_id"] for _, b in queue.drain()]
    assert len(ids) == 40 and len(set(ids)) == 40          # every event exactly once
    assert sum(results) >= 25                               # both relays did work in parallel or sequence
    assert set(ids) == {str(m.event_id) for m in msgs}
