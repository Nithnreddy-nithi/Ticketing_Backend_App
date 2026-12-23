"""Build one Elasticsearch document from the projection rows (pure functions, no I/O)."""

from datetime import datetime, timezone
from decimal import Decimal

from .models import EventProjection, ShowProjection


def event_fields(show_data: dict, event: EventProjection | None) -> dict:
    """Use whichever event information is NEWER: the copy carried inside the
    show.published message, or the EventProjection (updated by event.updated).
    Messages about different aggregates can arrive in any order."""
    from_show = show_data.get("event", {})
    if event is not None and event.version and event.version >= from_show.get("version", 0):
        return {"title": event.title, "performer": event.performer, "description": event.description,
                "category": event.category, "event_version": event.version}
    return {
        "title": from_show.get("title", ""),
        "performer": from_show.get("performer", ""),
        "description": from_show.get("description", ""),
        "category": from_show.get("category", ""),
        "event_version": from_show.get("version", 0),
    }


def show_document(show: ShowProjection, event: EventProjection | None) -> dict:
    d = show.data
    venue = d.get("venue", {})
    prices = d.get("prices", [])
    amounts = [Decimal(p["amount"]) for p in prices]
    doc = {
        "show_id": str(show.show_id),
        "event_id": str(show.event_id),
        "organizer_id": d.get("organizer_id"),
        "version": show.version,
        "venue": {"id": venue.get("id"), "name": venue.get("name"), "city": venue.get("city"),
                  "capacity": venue.get("capacity")},
        "starts_at": d.get("starts_at"),
        "ends_at": d.get("ends_at"),
        "high_demand": bool(d.get("high_demand")),
        # Precomputed for cheap "under ₹2000" filters and "cheapest first" sorting.
        "min_price": float(min(amounts)) if amounts else None,
        "max_price": float(max(amounts)) if amounts else None,
        "currency": prices[0]["currency"] if prices else None,
        "prices": [{"category_code": p["category_code"], "amount": float(Decimal(p["amount"]))} for p in prices],
        "indexed_at": datetime.now(timezone.utc).isoformat(),
        **event_fields(d, event),
    }
    if venue.get("latitude") is not None and venue.get("longitude") is not None:
        doc["location"] = {"lat": float(venue["latitude"]), "lon": float(venue["longitude"])}
    return doc
