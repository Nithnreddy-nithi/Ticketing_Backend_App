"""Apply catalogue events to the projection tables and the Elasticsearch index.

Each function runs INSIDE the consumer's transaction (ticketing_events.consumer.process),
after the dedupe row was inserted. The pattern for every message:

    1. make sure the row exists (INSERT ... ON CONFLICT DO NOTHING, version 0)
    2. lock it  (SELECT ... FOR UPDATE)            lock order: EVENT row, then SHOW rows
    3. version guard: incoming version <= stored → stale → do nothing
    4. update the row
    5. write Elasticsearch WHILE STILL HOLDING THE LOCK
    6. COMMIT (done by the consumer)

Step 5 is what keeps Elasticsearch in order: a second consumer handling a newer
message for the same show waits at step 2 until we commit, so it can never
write its document BEFORE ours and then be overwritten by our older one.
If the Elasticsearch write fails, the exception rolls the transaction back
(row unchanged, dedupe row gone) and the message is retried.
"""

import logging

from .documents import show_document
from .es import alias, ensure_index, get_client
from .models import EventProjection, ShowProjection

logger = logging.getLogger(__name__)
_index_ready = False


def _es():
    global _index_ready
    es = get_client()
    if not _index_ready:
        ensure_index(es)
        _index_ready = True
    return es


def _locked_event(event_id) -> EventProjection:
    EventProjection.objects.bulk_create([EventProjection(event_id=event_id)], ignore_conflicts=True)
    return EventProjection.objects.select_for_update().get(pk=event_id)


def _locked_show(show_id, event_id) -> ShowProjection:
    ShowProjection.objects.bulk_create([ShowProjection(show_id=show_id, event_id=event_id)], ignore_conflicts=True)
    return ShowProjection.objects.select_for_update().get(pk=show_id)


def _index_show(es, show: ShowProjection, event: EventProjection | None) -> None:
    es.index(index=alias(), id=str(show.show_id), document=show_document(show, event))


def _remove_show(es, show_id) -> None:
    # Search only contains bookable (published) shows. A missing document is
    # fine (never indexed, or already removed): deleting is idempotent.
    es.options(ignore_status=404).delete(index=alias(), id=str(show_id))


# ------------------------------------------------------------------ handlers' logic
def apply_show_published(envelope: dict) -> str:
    p, version = envelope["payload"], envelope["aggregate_version"]
    event = _locked_event(p["event_id"])                 # 1st lock: event (lock order)
    show = _locked_show(p["show_id"], p["event_id"])     # 2nd lock: show
    if version <= show.version:
        logger.info("stale show.published ignored", extra={"show_id": p["show_id"], "version": version,
                                                           "stored": show.version})
        return "stale"
    show.version, show.status = version, "published"
    show.data = {k: v for k, v in p.items() if k != "layout"}   # layout is for Booking, not search
    show.save(update_fields=["version", "status", "data", "updated_at"])
    _index_show(_es(), show, event if event.version else None)
    return "indexed"


def apply_show_cancelled(envelope: dict) -> str:
    p, version = envelope["payload"], envelope["aggregate_version"]
    _locked_event(p["event_id"])
    show = _locked_show(p["show_id"], p["event_id"])
    if version <= show.version:
        return "stale"
    # Even if show.published hasn't arrived yet, we store version + cancelled:
    # a LATE show.published (lower version) will then be rejected as stale.
    show.version, show.status = version, "cancelled"
    show.save(update_fields=["version", "status", "updated_at"])
    _remove_show(_es(), show.show_id)
    return "removed"


def apply_event_changed(envelope: dict) -> str:
    """event.published / event.updated: new title, description... for EVERY show
    of the event. One event → many documents: re-render each from the projection."""
    p, version = envelope["payload"], envelope["aggregate_version"]
    event = _locked_event(p["event_id"])
    if version <= event.version:
        return "stale"
    event.version = version
    event.title, event.performer = p.get("title", ""), p.get("performer", "")
    event.description = p.get("description", "")
    event.category = (p.get("category") or {}).get("slug", "")
    event.status = p.get("status", "")
    event.save(update_fields=["version", "title", "performer", "description", "category", "status", "updated_at"])
    shows = list(ShowProjection.objects.select_for_update().filter(event_id=event.event_id, status="published"))
    if shows:
        es = _es()
        operations = []
        for show in shows:
            operations += [{"index": {"_index": alias(), "_id": str(show.show_id)}}, show_document(show, event)]
        resp = es.bulk(operations=operations)
        if resp.get("errors"):
            # Partial bulk failure: raise so the WHOLE message is retried.
            # Safe, because re-rendering a document from the projection is idempotent.
            raise RuntimeError(f"bulk indexing failed for event {event.event_id}")
    return f"reindexed {len(shows)} shows"


def apply_event_cancelled(envelope: dict) -> str:
    p, version = envelope["payload"], envelope["aggregate_version"]
    event = _locked_event(p["event_id"])
    if version > event.version:
        event.version, event.status = version, "cancelled"
        event.save(update_fields=["version", "status", "updated_at"])
    # Phase 8 payloads carry each show's new version. Older (Phase 7) messages
    # only have show_ids; then we cancel without a per-show version check.
    shows = p.get("shows") or [{"show_id": sid, "version": None} for sid in p.get("show_ids", [])]
    es = _es()
    removed = 0
    for item in shows:
        show = _locked_show(item["show_id"], p["event_id"])
        new_version = item["version"] if item["version"] is not None else show.version + 1
        if new_version <= show.version:
            continue
        show.version, show.status = new_version, "cancelled"
        show.save(update_fields=["version", "status", "updated_at"])
        _remove_show(es, show.show_id)
        removed += 1
    return f"removed {removed} shows"
