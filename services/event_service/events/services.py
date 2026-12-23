"""Event Service use-cases: where business invariants, transactions and locks live.

Concurrency toolbox used in this file (each one where it fits best):

  pattern                         used in                 protects against
  ─────────────────────────────── ─────────────────────── ───────────────────────────────────────
  atomic conditional UPDATE (CAS) publish_event           two publishers racing; no lock held
  optimistic locking (version)    update_event/update_show lost updates between read and write
  pessimistic lock (FOR UPDATE)   cancel_event, *_show    check-then-act across several rows
  DB constraint (EXCLUSION)       publish_show            overlap of DIFFERENT shows at a venue

Lock ordering rule (deadlock prevention): always lock the EVENT row first,
then SHOW rows. Every function below follows it.
"""

import logging
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from rest_framework import status
from ticketing_common.errors import ApiError

from ticketing_events.outbox import record_event

from .messages import event_payload, show_published_payload
from .models import Category, Event, Show, ShowPrice, Status, Venue, VenueRow, VenueSection

logger = logging.getLogger(__name__)
MAX_VENUE_CAPACITY = 100_000


# ---------------------------------------------------------------- errors
class InvalidTransition(ApiError):
    status_code = status.HTTP_409_CONFLICT
    default_code = "invalid_state_transition"
    default_detail = "This action is not allowed in the resource's current state."


class VersionConflict(ApiError):
    status_code = status.HTTP_409_CONFLICT
    default_code = "version_conflict"
    default_detail = "The resource was modified by someone else. Reload and retry."


class BusinessRuleViolation(ApiError):
    # 422: the request is well-formed, but it breaks a business rule.
    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    default_code = "business_rule_violation"
    default_detail = "The request violates a business rule."


class VenueDoubleBooked(ApiError):
    status_code = status.HTTP_409_CONFLICT
    default_code = "venue_double_booked"
    default_detail = "Another published show already occupies this venue at that time."


def _constraint_name(exc: IntegrityError) -> str | None:
    cause = exc.__cause__
    diag = getattr(cause, "diag", None)
    return getattr(diag, "constraint_name", None)


# ---------------------------------------------------------------- categories
def create_category(*, slug: str, name: str) -> Category:
    try:
        with transaction.atomic():
            return Category.objects.create(slug=slug, name=name)
    except IntegrityError as exc:
        raise ApiError("Category slug already exists.", code="category_exists", status_code=409) from exc


# ---------------------------------------------------------------- venues
def create_venue(*, organizer_id, name, city, address="", latitude=None, longitude=None, sections) -> Venue:
    """Venue + sections + rows in ONE transaction: either the whole layout
    exists or none of it does (no half-built venue visible to anyone)."""
    capacity = sum(r["seat_to"] - r["seat_from"] + 1 for s in sections for r in s["rows"])
    if capacity > MAX_VENUE_CAPACITY:
        raise BusinessRuleViolation(
            f"Venue capacity {capacity} exceeds {MAX_VENUE_CAPACITY}.", code="capacity_too_large"
        )
    with transaction.atomic():
        venue = Venue.objects.create(
            organizer_id=organizer_id, name=name, city=city, address=address,
            latitude=latitude, longitude=longitude, capacity=capacity,
        )
        for position, s in enumerate(sections):
            section = VenueSection.objects.create(
                venue=venue, code=s["code"], name=s.get("name", ""), category_code=s["category_code"],
                position=position,
            )
            VenueRow.objects.bulk_create(
                [VenueRow(section=section, label=r["label"], seat_from=r["seat_from"], seat_to=r["seat_to"])
                 for r in s["rows"]]
            )
    logger.info("venue created", extra={"venue_id": str(venue.id), "capacity": capacity})
    return venue


# ---------------------------------------------------------------- events
def create_event(*, organizer_id, category: Category, title, description="", performer="") -> Event:
    return Event.objects.create(
        organizer_id=organizer_id, category=category, title=title, description=description, performer=performer
    )


def update_event(*, event_id, expected_version: int, changes: dict) -> Event:
    """Optimistic concurrency: UPDATE ... WHERE id = ? AND version = ?

    No lock is held while the user edits the form. If someone else saved in
    the meantime, the version no longer matches, 0 rows change, and we answer
    409 instead of silently overwriting their change (a "lost update").
    """
    now = timezone.now()
    with transaction.atomic():   # the UPDATE and its outbox row commit together
        updated = (
            Event.objects.filter(pk=event_id, version=expected_version)
            .exclude(status=Status.CANCELLED)
            # .update() bypasses auto_now, so updated_at is set explicitly.
            .update(**changes, version=F("version") + 1, updated_at=now)
        )
        current = Event.objects.select_related("category").get(pk=event_id)
        if updated == 0:
            if current.status == Status.CANCELLED:
                raise InvalidTransition("Cancelled events cannot be edited.")
            raise VersionConflict(details={"current_version": current.version})
        record_event("event.updated", aggregate_type="event", aggregate_id=current.id,
                     aggregate_version=current.version, payload=event_payload(current))
    return current


def publish_event(*, event_id) -> Event:
    """Compare-and-set in ONE statement: UPDATE ... WHERE status = 'draft'.

    PostgreSQL row-locks the row while updating, so of two concurrent
    publishers exactly one changes it (rowcount 1). The other gets rowcount 0
    and sees the new status. Publishing an already published event is a
    no-op success (idempotent), so client retries are safe.
    """
    now = timezone.now()
    with transaction.atomic():
        updated = Event.objects.filter(pk=event_id, status=Status.DRAFT).update(
            status=Status.PUBLISHED, published_at=now, version=F("version") + 1, updated_at=now
        )
        event = Event.objects.select_related("category").get(pk=event_id)
        if updated == 0 and event.status != Status.PUBLISHED:
            raise InvalidTransition(f"Cannot publish an event that is {event.status}.")
        if updated == 1:   # only the call that actually changed state announces it
            record_event("event.published", aggregate_type="event", aggregate_id=event.id,
                         aggregate_version=event.version, payload=event_payload(event))
    return event


def cancel_event(*, event_id) -> Event:
    """Cancel an event and ALL its shows atomically (a cascade across rows).

    FOR UPDATE on the event row means a concurrent create_show/publish_show
    (which also lock the event first) waits, then sees 'cancelled' and
    refuses. Without the lock, a show could be published in the gap between
    our status change and the shows UPDATE.
    """
    now = timezone.now()
    with transaction.atomic():
        event = Event.objects.select_for_update().get(pk=event_id)
        if event.status == Status.CANCELLED:
            return event  # idempotent
        event.status, event.cancelled_at = Status.CANCELLED, now
        event.version += 1
        event.save(update_fields=["status", "cancelled_at", "version", "updated_at"])
        to_cancel = Show.objects.filter(event=event).exclude(status=Status.CANCELLED)
        show_ids = [str(i) for i in to_cancel.values_list("id", flat=True)]
        cancelled = to_cancel.update(
            status=Status.CANCELLED, cancelled_at=now, version=F("version") + 1, updated_at=now
        )
        # ONE event for the whole cascade; consumers drop every listed show.
        # Each show's NEW version lets consumers apply their per-show ordering guard.
        # (show_ids kept for compatibility: fields are only ever added.)
        shows = [{"show_id": str(i), "version": v}
                 for i, v in Show.objects.filter(id__in=show_ids).values_list("id", "version")]
        record_event("event.cancelled", aggregate_type="event", aggregate_id=event.id,
                     aggregate_version=event.version,
                     payload={"event_id": str(event.id), "show_ids": show_ids, "shows": shows,
                              "cancelled_at": now.isoformat()})
    logger.info("event cancelled", extra={"event_id": str(event_id), "shows_cancelled": cancelled})
    return event


# ---------------------------------------------------------------- shows
def _validate_prices_against_venue(venue: Venue, prices: dict[str, Decimal]) -> None:
    unknown = set(prices) - venue.category_codes()
    if unknown:
        raise BusinessRuleViolation(
            "Prices given for seat categories this venue does not have.",
            code="unknown_price_category", details={"unknown": sorted(unknown)},
        )


def _replace_prices(show: Show, prices: dict[str, Decimal]) -> None:
    ShowPrice.objects.filter(show=show).delete()
    ShowPrice.objects.bulk_create([ShowPrice(show=show, category_code=c, amount=a) for c, a in prices.items()])


def create_show(*, event_id, venue: Venue, starts_at, ends_at, high_demand=False, prices: dict) -> Show:
    with transaction.atomic():
        event = Event.objects.select_for_update().get(pk=event_id)   # lock order: event first
        if event.status == Status.CANCELLED:
            raise InvalidTransition("Cannot add shows to a cancelled event.")
        if venue.organizer_id != event.organizer_id:
            # Tenant isolation: an organizer can't schedule into someone else's venue.
            raise BusinessRuleViolation("The venue must belong to the event's organizer.", code="venue_not_owned")
        if starts_at <= timezone.now():
            raise BusinessRuleViolation("A show must start in the future.", code="show_in_past")
        _validate_prices_against_venue(venue, prices)
        show = Show.objects.create(
            event=event, venue=venue, starts_at=starts_at, ends_at=ends_at, high_demand=high_demand
        )
        # New show: nothing to delete first, just one bulk INSERT.
        ShowPrice.objects.bulk_create([ShowPrice(show=show, category_code=c, amount=a) for c, a in prices.items()])
    return show


def update_show(*, show_id, expected_version: int, changes: dict, prices: dict | None) -> Show:
    """Only DRAFT shows are editable. Once published, Booking has built seat
    inventory from the schedule/layout/prices, so they become immutable."""
    with transaction.atomic():
        event_id = Show.objects.values_list("event_id", flat=True).get(pk=show_id)
        Event.objects.select_for_update().get(pk=event_id)              # 1. event
        show = Show.objects.select_for_update(of=("self",)).select_related("venue").get(pk=show_id)  # 2. show
        if show.status != Status.DRAFT:
            raise InvalidTransition("Only draft shows can be edited; cancel and recreate instead.")
        if show.version != expected_version:
            raise VersionConflict(details={"current_version": show.version})
        for field, value in changes.items():
            setattr(show, field, value)
        if show.ends_at <= show.starts_at:
            raise BusinessRuleViolation("ends_at must be after starts_at.", code="invalid_schedule")
        if show.starts_at <= timezone.now():
            raise BusinessRuleViolation("A show must start in the future.", code="show_in_past")
        if prices is not None:
            _validate_prices_against_venue(show.venue, prices)
            _replace_prices(show, prices)
        # Python-side `version += 1` is safe HERE because we hold the row lock
        # (FOR UPDATE); update_event has no lock, so it uses F("version") + 1.
        show.version += 1
        # update_fields: write only what changed, not every column of the row.
        show.save(update_fields=[*changes.keys(), "version", "updated_at"])
    return show


def publish_show(*, show_id) -> Show:
    """Pessimistic lock + business checks + DB exclusion constraint.

    Checks that need several rows or the current time (event published?
    every seat category priced? starts in future?) can't be CHECK
    constraints, so they run here under row locks. The no-overlap rule spans
    DIFFERENT shows (rows we haven't locked), so the EXCLUSION constraint is
    the final, race-proof arbiter.
    """
    now = timezone.now()
    with transaction.atomic():
        event_id = Show.objects.values_list("event_id", flat=True).get(pk=show_id)
        event = Event.objects.select_for_update().get(pk=event_id)
        show = Show.objects.select_for_update(of=("self",)).select_related("venue", "event__category").get(pk=show_id)

        if show.status == Status.PUBLISHED:
            return show  # idempotent retry
        if show.status == Status.CANCELLED:
            raise InvalidTransition("Cannot publish a cancelled show.")
        if event.status != Status.PUBLISHED:
            raise BusinessRuleViolation("Publish the event before its shows.", code="event_not_published")
        if show.starts_at <= now:
            raise BusinessRuleViolation("A show must start in the future.", code="show_in_past")
        missing = show.venue.category_codes() - set(show.prices.values_list("category_code", flat=True))
        if missing:
            raise BusinessRuleViolation(
                "Every seat category of the venue needs a price.",
                code="prices_incomplete", details={"missing": sorted(missing)},
            )

        show.status, show.published_at = Status.PUBLISHED, now
        show.version += 1
        try:
            with transaction.atomic():  # savepoint: keep the outer tx usable on failure
                show.save(update_fields=["status", "published_at", "version", "updated_at"])
        except IntegrityError as exc:
            if _constraint_name(exc) == "shows_no_overlap_per_venue":
                raise VenueDoubleBooked() from exc
            raise
        # Same transaction: if anything above failed, this row never exists.
        record_event("show.published", aggregate_type="show", aggregate_id=show.id,
                     aggregate_version=show.version, payload=show_published_payload(show))
    return show


def cancel_show(*, show_id) -> Show:
    now = timezone.now()
    with transaction.atomic():
        event_id = Show.objects.values_list("event_id", flat=True).get(pk=show_id)
        Event.objects.select_for_update().get(pk=event_id)
        show = Show.objects.select_for_update().get(pk=show_id)
        if show.status == Status.CANCELLED:
            return show
        show.status, show.cancelled_at = Status.CANCELLED, now
        show.version += 1
        show.save(update_fields=["status", "cancelled_at", "version", "updated_at"])
        record_event("show.cancelled", aggregate_type="show", aggregate_id=show.id,
                     aggregate_version=show.version,
                     payload={"show_id": str(show.id), "event_id": str(show.event_id), "cancelled_at": now.isoformat()})
    return show


# ---------------------------------------------------------------- read rules
def visible_events(user):
    """Drafts are private to their owner (and admins). Everything else is public.

    Non-owners asking for someone's draft get 404, not 403: a 403 would
    confirm that the draft exists (information leak).
    """
    qs = Event.objects.select_related("category")
    if getattr(user, "is_authenticated", False) and user.role == "admin":
        return qs
    public = qs.exclude(status=Status.DRAFT)
    if getattr(user, "is_authenticated", False):
        return public | qs.filter(organizer_id=user.id)
    return public


def visible_shows(user):
    qs = Show.objects.select_related("event", "venue").prefetch_related("prices")
    if getattr(user, "is_authenticated", False) and user.role == "admin":
        return qs
    public = qs.exclude(status=Status.DRAFT).exclude(event__status=Status.DRAFT)
    if getattr(user, "is_authenticated", False):
        return public | qs.filter(event__organizer_id=user.id)
    return public
