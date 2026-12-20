"""Reliable domain events between services.

    service transaction                         relay process                 consumer process
    ───────────────────                         ─────────────                 ────────────────
    UPDATE shows ...           ┐                SELECT ... FOR UPDATE         get message
    INSERT INTO outbox_messages┘ one COMMIT     SKIP LOCKED                   BEGIN
                                                publish + broker confirm      INSERT processed_messages (dedupe)
                                                UPDATE published_at           handler(...)
                                                                              COMMIT → ack

Guarantee: at-least-once delivery. Consumers dedupe by event_id and order by
aggregate_version, which makes the overall effect exactly-once.
"""

__version__ = "0.1.0"
