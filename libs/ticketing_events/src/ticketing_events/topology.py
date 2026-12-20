"""RabbitMQ topology as code: exchanges, queues, bindings, dead-letter queues.

    producer ──► exchange (topic) ──binding: routing key pattern──► queue ──► consumer
                                                                        └─ fails 5× ──► dlx ──► <queue>.dlq

Why declared centrally, and by BOTH producers and consumers?
  * A message published to an exchange with no bound queue is DROPPED. If the
    Booking consumer hasn't started yet (or doesn't exist yet: Phase 10), its
    queue must still exist so events wait there instead of vanishing.
  * Declarations are idempotent: declaring an existing queue with the same
    arguments is a no-op, so every process can safely declare everything.
Trade-off: one shared file knows every queue (some coupling). Alternative:
each consumer declares only its own queue, and messages sent before it ever
started are lost; we'd rather keep them.
"""

DLX = "dlx"

# One topic exchange per PRODUCING service.
EXCHANGES = ["user.events", "event.events", "booking.events"]

# queue name -> list of (exchange, routing-key pattern).  "*" = one word, "#" = zero or more.
QUEUES = {
    # Revocations reach every service that verifies tokens (closes the Phase 5 gap).
    "event-service.user-events": [("user.events", "user.tokens_revoked")],
    "search-service.user-events": [("user.events", "user.tokens_revoked")],
    "booking-service.user-events": [
        ("user.events", "user.tokens_revoked"),
        ("user.events", "user.deactivated"),
    ],
    # Catalogue changes. Consumers arrive in Phase 8 (Search) and Phase 10 (Booking);
    # until then, events wait safely in these durable queues.
    "search-service.event-events": [("event.events", "event.*"), ("event.events", "show.*")],
    "booking-service.event-events": [
        ("event.events", "show.published"),
        ("event.events", "show.cancelled"),
        ("event.events", "event.cancelled"),
    ],
}

# After this many failed deliveries, a message moves to <queue>.dlq for a human to inspect.
DELIVERY_LIMIT = 5


def queue_arguments() -> dict:
    return {
        # Quorum queue: replicated (Raft), durable, and it COUNTS redeliveries,
        # which is what makes x-delivery-limit possible.
        "x-queue-type": "quorum",
        "x-delivery-limit": DELIVERY_LIMIT,
        "x-dead-letter-exchange": DLX,
    }


def declare_topology(channel) -> None:
    channel.exchange_declare(exchange=DLX, exchange_type="direct", durable=True)
    for name in EXCHANGES:
        channel.exchange_declare(exchange=name, exchange_type="topic", durable=True)
    for queue, bindings in QUEUES.items():
        dlq = f"{queue}.dlq"
        channel.queue_declare(queue=dlq, durable=True)
        channel.queue_bind(queue=dlq, exchange=DLX, routing_key=queue)
        channel.queue_declare(
            queue=queue, durable=True,
            arguments={**queue_arguments(), "x-dead-letter-routing-key": queue},
        )
        for exchange, pattern in bindings:
            channel.queue_bind(queue=queue, exchange=exchange, routing_key=pattern)
