"""The Search Service's own copy of the catalogue: a PROJECTION built from events.

    events from RabbitMQ ──► projection tables (PostgreSQL, search_db) ──► Elasticsearch documents
                             source of truth FOR THIS SERVICE             derived, rebuildable

Why keep a projection in PostgreSQL instead of writing straight to Elasticsearch?
  * Ordering: version checks run as row-locked SQL, the same tools as Phase 6.
  * Rebuilds: a new index (Phase 9) is filled from these rows, with no need to
    replay months of messages.
  * Cross-aggregate merging: a show document needs the LATEST event title,
    which may have arrived in a different message than the show itself.
"""

from django.db import models


class EventProjection(models.Model):
    event_id = models.UUIDField(primary_key=True)
    version = models.PositiveIntegerField(default=0)     # 0 = placeholder row, nothing applied yet
    title = models.CharField(max_length=200, blank=True)
    performer = models.CharField(max_length=200, blank=True)
    description = models.TextField(blank=True)
    category = models.CharField(max_length=50, blank=True)
    status = models.CharField(max_length=10, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "event_projections"


class ShowProjection(models.Model):
    show_id = models.UUIDField(primary_key=True)
    event_id = models.UUIDField(db_index=True)           # "all shows of event X" for event.updated
    version = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=10, blank=True)  # published | cancelled
    # The show.published payload (minus the layout, which search doesn't need).
    data = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "show_projections"
        indexes = [models.Index(fields=["event_id", "status"], name="show_proj_event_status_idx")]
