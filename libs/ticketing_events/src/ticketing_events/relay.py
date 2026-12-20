"""Outbox relay: moves committed outbox rows to RabbitMQ.

One cycle:
    BEGIN
      SELECT ... FROM outbox_messages
       WHERE published_at IS NULL AND available_at <= now()
       ORDER BY id LIMIT 100
       FOR UPDATE SKIP LOCKED              ← several relays never grab the same row
      for each row: publish, wait for broker confirm
      UPDATE published_at = now()          (or attempts+1, back-off, last_error)
    COMMIT

Failure analysis (why this is AT-LEAST-once, never at-most-once):
  * crash BEFORE publish            → rows still unpublished → next cycle sends them
  * crash AFTER confirm, BEFORE COMMIT → published_at never saved → sent AGAIN (duplicate)
  * broker down                     → PublishError → back-off, retried later; nothing lost
Duplicates are therefore possible and consumers MUST dedupe (consumer.py).
"""

import logging
import signal
import threading
import time
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import OutboxMessage
from .rabbit import ConfirmingPublisher, PublishError

logger = logging.getLogger(__name__)

MAX_BACKOFF_SECONDS = 300


def backoff_seconds(attempts: int) -> int:
    """Exponential back-off: 2, 4, 8, ... capped at 5 minutes. Never give up:
    an outbox row is a promise that the event WILL be delivered."""
    return min(2 ** attempts, MAX_BACKOFF_SECONDS)


class OutboxRelay:
    def __init__(self, publisher=None, batch_size: int = 100):
        self.publisher = publisher or ConfirmingPublisher()
        self.batch_size = batch_size
        self._stop = False

    def run_once(self) -> dict:
        """Publish one batch. Returns counts (handy for tests and logs)."""
        stats = {"published": 0, "failed": 0}
        now = timezone.now()
        with transaction.atomic():
            batch = list(
                OutboxMessage.objects.select_for_update(skip_locked=True)
                .filter(published_at__isnull=True, available_at__lte=now)
                .order_by("id")[: self.batch_size]
            )
            for msg in batch:
                try:
                    self.publisher.publish(exchange=msg.exchange, routing_key=msg.event_type, envelope=msg.envelope)
                except PublishError as exc:
                    msg.attempts += 1
                    msg.available_at = timezone.now() + timedelta(seconds=backoff_seconds(msg.attempts))
                    msg.last_error = str(exc)[:1000]
                    msg.save(update_fields=["attempts", "available_at", "last_error"])
                    stats["failed"] += 1
                    logger.warning("outbox publish failed", extra={"event_id": str(msg.event_id), "error": str(exc)})
                    if "connection problem" in str(exc):
                        break  # broker is down: stop this batch, the rest stay pending
                    continue
                msg.published_at = timezone.now()
                msg.save(update_fields=["published_at"])
                stats["published"] += 1
        if stats["published"] or stats["failed"]:
            logger.info("outbox relay cycle", extra=stats)
        return stats

    def run_forever(self, poll_interval: float = 1.0) -> None:
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, self._handle_stop)   # docker stop → finish the batch, then exit
            signal.signal(signal.SIGINT, self._handle_stop)
        logger.info("outbox relay started")
        while not self._stop:
            try:
                stats = self.run_once()
            except Exception:  # noqa: BLE001 - DB hiccup etc.: log, wait, keep the relay alive
                logger.exception("outbox relay cycle crashed")
                stats = {"published": 0}
            if stats["published"] < self.batch_size:   # a full batch means more may be waiting
                time.sleep(poll_interval)
        self.publisher.close()

    def _handle_stop(self, *_):
        self._stop = True


def prune_published(older_than_days: int = 7) -> int:
    """Published rows are history only; delete them so the table stays small."""
    cutoff = timezone.now() - timedelta(days=older_than_days)
    deleted, _ = OutboxMessage.objects.filter(published_at__lt=cutoff).delete()
    return deleted
