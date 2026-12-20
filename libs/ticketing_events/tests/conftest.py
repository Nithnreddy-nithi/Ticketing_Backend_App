import json
import threading
import time

import pika
import pytest
from django.conf import settings

from ticketing_events.topology import DLX, declare_topology, queue_arguments

TEST_QUEUE = "test.lib"            # bound to event.events with "test.#"
TEST_DLQ = f"{TEST_QUEUE}.dlq"


def _connection():
    return pika.BlockingConnection(pika.URLParameters(settings.RABBITMQ_URL))


@pytest.fixture(scope="session")
def broker():
    """A real RabbitMQ: skip these tests if none is reachable."""
    try:
        conn = _connection()
    except Exception:  # noqa: BLE001
        pytest.skip("RabbitMQ not reachable")
    ch = conn.channel()
    declare_topology(ch)
    ch.queue_declare(queue=TEST_DLQ, durable=True)
    ch.queue_bind(queue=TEST_DLQ, exchange=DLX, routing_key=TEST_QUEUE)
    ch.queue_declare(queue=TEST_QUEUE, durable=True,
                     arguments={**queue_arguments(), "x-dead-letter-routing-key": TEST_QUEUE})
    ch.queue_bind(queue=TEST_QUEUE, exchange="event.events", routing_key="test.#")
    conn.close()
    yield


@pytest.fixture
def queue(broker):
    """Empty test queue + DLQ before and after each test; returns helpers."""
    conn = _connection()
    ch = conn.channel()

    def purge():
        ch.queue_purge(TEST_QUEUE)
        ch.queue_purge(TEST_DLQ)

    def drain(name=TEST_QUEUE, wait=2.0):
        """Read everything currently in a queue (ack it). Waits up to `wait` s for the first message."""
        out, deadline = [], time.time() + wait
        while True:
            method, props, body = ch.basic_get(name, auto_ack=True)
            if method is None:
                if out or time.time() > deadline:
                    return out
                time.sleep(0.05)
                continue
            out.append((props, json.loads(body)))

    def publish_raw(body: bytes, routing_key="test.raw"):
        ch.basic_publish("event.events", routing_key, body, properties=pika.BasicProperties(delivery_mode=2))

    purge()
    helpers = type("Q", (), {"drain": staticmethod(drain), "purge": staticmethod(purge),
                             "publish_raw": staticmethod(publish_raw), "channel": ch})
    yield helpers
    purge()
    conn.close()


def run_consumer_for(consumer, seconds):
    """Run a real Consumer in a thread for a while, then stop it cleanly."""
    thread = threading.Thread(target=consumer.run, daemon=True)
    thread.start()
    time.sleep(seconds)
    consumer.connection.add_callback_threadsafe(consumer.channel.stop_consuming)
    thread.join(timeout=10)
