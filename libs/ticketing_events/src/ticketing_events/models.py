import uuid

from django.db import models
from django.utils import timezone


class OutboxMessage(models.Model):
    """An event waiting to be published, written in the SAME transaction as the
    business change that caused it. If that transaction rolls back, this row
    never existed. If it commits, the relay will publish it eventually.
    """

    # bigint id: gives a stable publish ORDER (insertion order) for the relay.
    id = models.BigAutoField(primary_key=True)
    event_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)   # consumers dedupe on this
    event_type = models.CharField(max_length=100)          # "show.published" = the routing key
    exchange = models.CharField(max_length=100)            # "event.events"
    aggregate_type = models.CharField(max_length=50)       # "show"
    aggregate_id = models.CharField(max_length=64)         # the show's UUID
    aggregate_version = models.PositiveIntegerField()      # consumers ignore older versions
    envelope = models.JSONField()                          # the full message body, built at write time
    created_at = models.DateTimeField(default=timezone.now)
    # relay bookkeeping
    published_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    available_at = models.DateTimeField(default=timezone.now)   # back-off: don't retry before this
    last_error = models.TextField(blank=True)

    class Meta:
        db_table = "outbox_messages"
        indexes = [
            # The relay's only query: "unpublished, due, oldest first". A PARTIAL
            # index covers only pending rows, so it stays tiny even when millions
            # of published rows accumulate.
            models.Index(
                fields=["available_at", "id"],
                name="outbox_pending_idx",
                condition=models.Q(published_at__isnull=True),
            ),
        ]

    def __str__(self):
        return f"{self.event_type} {self.aggregate_id} v{self.aggregate_version}"


class ProcessedMessage(models.Model):
    """Consumer-side dedupe: one row per event_id already handled.

    Inserted in the same transaction as the handler's database writes, so
    "handled" and "recorded as handled" can't diverge. A duplicate delivery
    hits the primary key and is skipped.
    """

    event_id = models.UUIDField(primary_key=True)
    queue = models.CharField(max_length=100)
    event_type = models.CharField(max_length=100)
    processed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "processed_messages"
        indexes = [models.Index(fields=["processed_at"], name="processed_at_idx")]  # for pruning
