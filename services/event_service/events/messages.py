"""Payloads of the domain events this service publishes (docs/events.md).

These dicts are a PUBLIC CONTRACT: Search and Booking parse them. Rules:
  * add fields freely (consumers ignore what they don't know: tolerant reader)
  * never rename or remove a field without bumping schema_version
  * only JSON types: UUIDs and Decimals become strings, datetimes become ISO 8601 UTC
"""

from .models import Event, Show


def _iso(dt):
    return dt.isoformat() if dt else None


def event_payload(event: Event) -> dict:
    return {
        "event_id": str(event.id),
        "organizer_id": str(event.organizer_id),
        "title": event.title,
        "description": event.description,
        "performer": event.performer,
        "category": {"id": str(event.category_id), "slug": event.category.slug, "name": event.category.name},
        "status": event.status,
        "published_at": _iso(event.published_at),
    }


def show_published_payload(show: Show) -> dict:
    """Everything Booking needs to build seat inventory and Search needs to
    index the show, so neither has to call us back (event-carried state transfer)."""
    venue = show.venue
    event = show.event
    return {
        "show_id": str(show.id),
        "event_id": str(event.id),
        "organizer_id": str(event.organizer_id),
        "event": {
            "title": event.title,
            "performer": event.performer,
            "description": event.description,
            "category": event.category.slug,
            # Lets consumers tell whether these event fields are older than an
            # event.updated they already processed (cross-aggregate ordering).
            "version": event.version,
        },
        "venue": {
            "id": str(venue.id),
            "name": venue.name,
            "city": venue.city,
            "latitude": str(venue.latitude) if venue.latitude is not None else None,
            "longitude": str(venue.longitude) if venue.longitude is not None else None,
            "capacity": venue.capacity,
        },
        "starts_at": _iso(show.starts_at),
        "ends_at": _iso(show.ends_at),
        "high_demand": show.high_demand,
        # Money as strings: JSON numbers are floats in many languages.
        "prices": [
            {"category_code": p.category_code, "amount": str(p.amount), "currency": p.currency}
            for p in show.prices.order_by("category_code")
        ],
        "layout": venue.compact_layout(),   # a few KB, not one entry per seat
    }
