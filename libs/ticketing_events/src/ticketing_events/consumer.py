"""Idempotent consumer: at-least-once delivery + dedupe = effectively-once processing.

For each message:
    BEGIN
      INSERT INTO processed_messages (event_id)     ← duplicate? PK violation → skip
      handler(envelope)                             ← the service's reaction
    COMMIT
    basic_ack                                       ← only AFTER commit

Outcomes:
  handled            → ack (removed from queue)
  duplicate          → ack (already done before)
  unknown event_type → ack + log (tolerant reader: new producer events must not break old consumers)
  TransientError     → wait (1, 2, 4 … 60 s) and retry in place; never dead-lettered for an outage
  other handler error → nack(requeue=True): redelivered; after DELIVERY_LIMIT tries → dead-letter queue
  unparseable JSON   → reject(requeue=False): straight to the DLQ (retrying can't fix it)

Why ack AFTER commit: if we acked first and then crashed before committing, the
broker has forgotten the message and our DB never recorded it → lost.
If we commit and crash before acking, the message is redelivered and the dedupe
row turns it into a harmless duplicate.
"""

import json
import logging
import signal
import threading
import time
import uuid

from django.conf import settings
from django.db import IntegrityError, close_old_connections, transaction
from django.utils.module_loading import import_string
from pika.exceptions import AMQPConnectionError, ChannelClosedByBroker, ConnectionClosed, StreamLostError

from .models import ProcessedMessage
from .rabbit import connect
from .topology import declare_topology

logger = logging.getLogger(__name__)


class PoisonMessage(Exception):
    """A message that can never be processed (bad JSON, missing envelope fields)."""


class TransientError(Exception):
    """Raise from a handler when the failure is OUTSIDE the message, a
    dependency that is temporarily down (Elasticsearch, Redis, another API).

    The consumer then waits and retries the SAME message in place, with
    back-off, and does NOT nack it. Nacking would count toward the queue's
    delivery limit: a 30-second Elasticsearch outage would burn all 5
    deliveries in under a second and dead-letter perfectly good messages.
    Bugs (any other exception) still go through nack → delivery limit → DLQ.
    """


def parse(body: bytes) -> dict:
    try:
        envelope = json.loads(body)
        uuid.UUID(envelope["event_id"])
        envelope["event_type"], envelope["payload"]  # noqa: B018 - presence check
    except (ValueError, KeyError, TypeError) as exc:
        raise PoisonMessage(str(exc)) from exc
    return envelope


def load_handlers(mapping: dict) -> dict:
    return {event_type: import_string(path) if isinstance(path, str) else path for event_type, path in mapping.items()}


def process(envelope: dict, *, queue: str, handlers: dict) -> str:
    """Pure processing step (no RabbitMQ), so tests can call it directly.
    Returns "handled" | "duplicate" | "ignored". Handler exceptions propagate."""
    handler = handlers.get(envelope["event_type"])
    if handler is None:
        logger.info("no handler; ignoring", extra={"event_type": envelope["event_type"], "queue": queue})
        return "ignored"
    with transaction.atomic():
        try:
            # Savepoint around ONLY the dedupe insert. If two consumers got the
            # same event at once, the second INSERT waits for the first's commit,
            # then fails here → "duplicate". The handler never runs twice.
            with transaction.atomic():
                ProcessedMessage.objects.create(
                    event_id=envelope["event_id"], queue=queue, event_type=envelope["event_type"]
                )
        except IntegrityError:
            return "duplicate"
        # An IntegrityError raised INSIDE the handler is a real failure, not a
        # duplicate: it propagates, the transaction rolls back, the message is retried.
        handler(envelope)
    return "handled"


class Consumer:
    def __init__(self, queue: str, handlers: dict, prefetch: int = 10, transient_backoff: float = 1.0,
                 transient_max_backoff: float = 60.0):
        self.queue = queue
        self.transient_backoff = transient_backoff
        self.transient_max_backoff = transient_max_backoff
        self.handlers = load_handlers(handlers)
        self.prefetch = prefetch
        self.connection = None
        self.channel = None
        self._stopping = False

    def _on_message(self, channel, method, properties, body):
        close_old_connections()   # long-running process: drop dead/expired DB connections
        try:
            envelope = parse(body)
        except PoisonMessage as exc:
            logger.error("poison message → DLQ", extra={"queue": self.queue, "error": str(exc)})
            channel.basic_reject(method.delivery_tag, requeue=False)
            return
        delay = self.transient_backoff
        while True:
            try:
                outcome = process(envelope, queue=self.queue, handlers=self.handlers)
                break
            except TransientError as exc:
                if self._stopping:
                    # Shutting down mid-outage: give the message back WITHOUT
                    # it counting as a failure... nack(requeue) would count, so
                    # we simply don't ack; closing the channel returns it.
                    return
                logger.warning("dependency unavailable; retrying in place",
                               extra={"event_id": envelope["event_id"], "error": str(exc), "in_s": delay})
                # sleep via the connection so heartbeats keep flowing during long outages
                self.connection.sleep(delay)
                delay = min(delay * 2, self.transient_max_backoff)
                close_old_connections()
            except Exception:  # noqa: BLE001 - a bug → redeliver (limit → DLQ)
                logger.exception("handler failed; requeueing", extra={"event_id": envelope["event_id"]})
                channel.basic_nack(method.delivery_tag, requeue=True)
                return
        channel.basic_ack(method.delivery_tag)
        logger.info("message processed", extra={"event_id": envelope["event_id"], "outcome": outcome})

    def run_forever(self, max_backoff: float = 30.0):
        """Keep consuming across broker restarts and network blips.

        When the connection drops, any message we were processing was NOT
        acked (we ack only after commit), so the broker redelivers it and the
        dedupe table makes that redelivery harmless.
        """
        delay = 1.0
        while not self._stopping:
            try:
                self.run()
                delay = 1.0
            except (AMQPConnectionError, ConnectionClosed, StreamLostError, ChannelClosedByBroker) as exc:
                logger.warning("broker connection lost; reconnecting", extra={"error": type(exc).__name__, "in_s": delay})
                time.sleep(delay)
                delay = min(delay * 2, max_backoff)   # 1, 2, 4, ... 30 s

    def stop(self):
        self._stopping = True
        if self.channel is not None and self.channel.is_open:
            self.channel.stop_consuming()

    def run(self):
        self.connection = connect()
        self.channel = self.connection.channel()
        declare_topology(self.channel)
        # prefetch: at most N unacked messages in flight to this consumer; the
        # rest stay in the queue for other consumers (fair load balancing).
        self.channel.basic_qos(prefetch_count=self.prefetch)
        self.channel.basic_consume(queue=self.queue, on_message_callback=self._on_message, auto_ack=False)
        if threading.current_thread() is threading.main_thread():
            # docker stop sends SIGTERM: finish the current message, then exit cleanly.
            # (Python only allows signal handlers in the main thread; tests run us in a thread.)
            signal.signal(signal.SIGTERM, lambda *_: self.stop())
        logger.info("consumer started", extra={"queue": self.queue})
        try:
            self.channel.start_consuming()
        finally:
            if self.connection is not None and self.connection.is_open:
                self.connection.close()


def consumers_config() -> dict:
    """queue name -> {event_type: handler path}.

    TICKETING_EVENTS = {"CONSUMERS": {"search-service.event-events": {...}, "search-service.user-events": {...}}}
    One process consumes ONE queue (run several processes for several queues),
    so a slow catalogue queue can never delay revocations, and each scales alone.
    """
    cfg = settings.TICKETING_EVENTS
    if "CONSUMERS" in cfg:
        return cfg["CONSUMERS"]
    return {cfg["CONSUMER_QUEUE"]: cfg["HANDLERS"]}   # single-queue shorthand


def consumer_from_settings(queue: str | None = None) -> Consumer:
    consumers = consumers_config()
    if queue is None:
        if len(consumers) != 1:
            raise ValueError(f"This service consumes several queues; pass --queue one of: {sorted(consumers)}")
        queue = next(iter(consumers))
    if queue not in consumers:
        raise ValueError(f"Unknown queue {queue!r}; configured: {sorted(consumers)}")
    return Consumer(queue, consumers[queue], prefetch=settings.TICKETING_EVENTS.get("PREFETCH", 10))
