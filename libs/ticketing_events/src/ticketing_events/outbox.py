"""Write side: record a domain event in the outbox, inside the caller's transaction.

    with transaction.atomic():
        show.save()
        record_event("show.published", aggregate_type="show", aggregate_id=show.id,
                     aggregate_version=show.version, payload={...})

The dual-write problem this solves: "save to DB, then publish to RabbitMQ"
can crash in between (event lost) or publish then fail to commit (event about
something that never happened). One local transaction can't span two systems,
so we make the event PART OF the database change and publish it afterwards.
"""

import uuid
from datetime import datetime, timezone

from django.conf import settings
from django.db import transaction
from django.utils import timezone as dj_timezone

from .models import OutboxMessage

SCHEMA_VERSION = 1


class OutboxMisuse(RuntimeError):
    pass


def _events_setting(name, default=None):
    return getattr(settings, "TICKETING_EVENTS", {}).get(name, default)


def _correlation_id():
    try:
        from ticketing_common.request_id import get_request_id
    except ImportError:  # pragma: no cover
        return None
    return get_request_id()


def build_envelope(*, event_id, event_type, aggregate_type, aggregate_id, aggregate_version, payload) -> dict:
    """Every message has the same envelope; consumers rely ONLY on these fields
    plus the payload keys they need (tolerant reader)."""
    return {
        "event_id": str(event_id),
        "event_type": event_type,
        "aggregate_type": aggregate_type,
        "aggregate_id": str(aggregate_id),
        "aggregate_version": int(aggregate_version),
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "producer": _events_setting("PRODUCER", "unknown"),
        "schema_version": SCHEMA_VERSION,
        "correlation_id": _correlation_id(),
        "payload": payload,
    }


def record_event(event_type, *, aggregate_type, aggregate_id, aggregate_version, payload, exchange=None):
    """Insert an outbox row. MUST be called inside transaction.atomic().

    Outside a transaction (autocommit), this INSERT would commit on its own,
    separately from the business change, which is exactly the dual write we're
    avoiding. So we refuse loudly instead of silently being unsafe.
    """
    if not transaction.get_connection().in_atomic_block:
        raise OutboxMisuse("record_event() must be called inside transaction.atomic()")
    event_id = uuid.uuid4()
    return OutboxMessage.objects.create(
        event_id=event_id,
        event_type=event_type,
        exchange=exchange or _events_setting("EXCHANGE"),
        aggregate_type=aggregate_type,
        aggregate_id=str(aggregate_id),
        aggregate_version=aggregate_version,
        envelope=build_envelope(
            event_id=event_id, event_type=event_type, aggregate_type=aggregate_type,
            aggregate_id=aggregate_id, aggregate_version=aggregate_version, payload=payload,
        ),
        available_at=dj_timezone.now(),
    )
