"""Event Service data model.

    Category 1──* Event *──1 (organizer_id: UUID, external)
                    │
                    1
                    │
                    * Show *──1 Venue 1──* VenueSection 1──* VenueRow
                    │
                    1──* ShowPrice (one per seat category used by the venue)

Invariants are enforced at the LOWEST layer that can enforce them:
  - single-row facts        -> CHECK constraints          (DB)
  - uniqueness              -> UNIQUE constraints         (DB)
  - no overlapping shows    -> EXCLUSION constraint       (DB, needs btree_gist)
  - cross-row / time-based  -> services.py in a transaction (app + locks)
See docs/guide/08-transactions-and-invariants.md.
"""

import uuid

from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import DateTimeRangeField, RangeOperators
from django.db import models
from django.db.models import F, Func, Q


class Status(models.TextChoices):
    DRAFT = "draft"
    PUBLISHED = "published"
    CANCELLED = "cancelled"


class TimeStamped(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class Category(TimeStamped):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    slug = models.SlugField(max_length=50, unique=True)
    name = models.CharField(max_length=100)

    class Meta:
        db_table = "categories"
        ordering = ["name"]

    def __str__(self):
        return self.name


class Venue(TimeStamped):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # External reference to the User Service: a plain UUID, NO foreign key.
    # Another service owns users; we can't (and mustn't) join against them.
    organizer_id = models.UUIDField(db_index=True)
    name = models.CharField(max_length=200)
    city = models.CharField(max_length=100, db_index=True)
    address = models.CharField(max_length=300, blank=True)
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    # Denormalised sum of all rows' seats. Safe ONLY because the layout is
    # immutable after creation (no endpoint edits sections/rows).
    capacity = models.PositiveIntegerField()

    class Meta:
        db_table = "venues"
        constraints = [
            models.CheckConstraint(condition=Q(capacity__gt=0), name="venues_capacity_positive"),
            models.CheckConstraint(
                condition=Q(latitude__isnull=True) | Q(latitude__gte=-90, latitude__lte=90),
                name="venues_latitude_range",
            ),
            models.CheckConstraint(
                condition=Q(longitude__isnull=True) | Q(longitude__gte=-180, longitude__lte=180),
                name="venues_longitude_range",
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.city})"

    def category_codes(self) -> set[str]:
        return set(self.sections.values_list("category_code", flat=True))

    def compact_layout(self) -> list[dict]:
        """Few-KB layout description; Phase 7 ships it inside show.published."""
        return [
            {
                "section": s.code,
                "name": s.name,
                "category": s.category_code,
                "rows": [{"row": r.label, "from": r.seat_from, "to": r.seat_to} for r in s.rows.all()],
            }
            for s in self.sections.prefetch_related("rows").order_by("position")
        ]


class VenueSection(models.Model):
    venue = models.ForeignKey(Venue, on_delete=models.CASCADE, related_name="sections")
    code = models.CharField(max_length=20)            # "A", "BALCONY-L"
    name = models.CharField(max_length=100, blank=True)
    category_code = models.CharField(max_length=30)   # "PLATINUM" -> priced per show
    position = models.PositiveSmallIntegerField()

    class Meta:
        db_table = "venue_sections"
        constraints = [models.UniqueConstraint(fields=["venue", "code"], name="sections_unique_code_per_venue")]


class VenueRow(models.Model):
    section = models.ForeignKey(VenueSection, on_delete=models.CASCADE, related_name="rows")
    label = models.CharField(max_length=10)
    seat_from = models.PositiveIntegerField()
    seat_to = models.PositiveIntegerField()

    class Meta:
        db_table = "venue_rows"
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["section", "label"], name="rows_unique_label_per_section"),
            models.CheckConstraint(condition=Q(seat_from__gte=1), name="rows_seat_from_positive"),
            models.CheckConstraint(condition=Q(seat_to__gte=F("seat_from")), name="rows_seat_range_valid"),
        ]

    @property
    def seat_count(self) -> int:
        return self.seat_to - self.seat_from + 1


class Event(TimeStamped):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organizer_id = models.UUIDField(db_index=True)
    category = models.ForeignKey(Category, on_delete=models.PROTECT, related_name="events")
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    performer = models.CharField(max_length=200, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT, db_index=True)
    # Incremented on EVERY change. Two uses:
    #  1. optimistic concurrency for PATCH (client must send the version it read)
    #  2. ordering guard for consumers of our events (Phase 7/9: aggregate_version)
    version = models.PositiveIntegerField(default=1)
    published_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "events"
        constraints = [
            models.CheckConstraint(condition=Q(status__in=Status.values), name="events_status_valid"),
            # A published event has a publish time; a cancelled one a cancel time.
            models.CheckConstraint(
                condition=~Q(status=Status.PUBLISHED) | Q(published_at__isnull=False),
                name="events_published_has_timestamp",
            ),
            models.CheckConstraint(
                condition=~Q(status=Status.CANCELLED) | Q(cancelled_at__isnull=False),
                name="events_cancelled_has_timestamp",
            ),
        ]
        indexes = [models.Index(fields=["organizer_id", "status"], name="events_org_status_idx")]

    def __str__(self):
        return self.title


class TsTzRange(Func):
    """tstzrange(starts_at, ends_at, '[)'): half-open interval, so a show ending
    at 20:00 and the next starting at 20:00 do NOT overlap."""

    function = "TSTZRANGE"
    output_field = DateTimeRangeField()


class Show(TimeStamped):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event = models.ForeignKey(Event, on_delete=models.CASCADE, related_name="shows")
    # PROTECT: a venue with shows can't be deleted out from under them.
    venue = models.ForeignKey(Venue, on_delete=models.PROTECT, related_name="shows")
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT, db_index=True)
    high_demand = models.BooleanField(default=False)  # Booking puts these behind the waiting room
    version = models.PositiveIntegerField(default=1)
    published_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "shows"
        ordering = ["starts_at"]
        constraints = [
            models.CheckConstraint(condition=Q(ends_at__gt=F("starts_at")), name="shows_ends_after_start"),
            models.CheckConstraint(condition=Q(status__in=Status.values), name="shows_status_valid"),
            models.CheckConstraint(
                condition=~Q(status=Status.PUBLISHED) | Q(published_at__isnull=False),
                name="shows_published_has_timestamp",
            ),
            # THE invariant no application check can guarantee under concurrency:
            # two PUBLISHED shows at the same venue must never overlap in time.
            # GiST index + "=" on venue and "&&" (overlaps) on the time range.
            ExclusionConstraint(
                name="shows_no_overlap_per_venue",
                expressions=[
                    ("venue", RangeOperators.EQUAL),
                    (TsTzRange("starts_at", "ends_at", models.Value("[)")), RangeOperators.OVERLAPS),
                ],
                condition=Q(status=Status.PUBLISHED),
            ),
        ]

    def __str__(self):
        return f"{self.event.title} @ {self.starts_at:%Y-%m-%d %H:%M}"

    @property
    def organizer_id(self):
        # Lets IsOwnerOrAdmin (owner_field="organizer_id") work for shows too.
        return self.event.organizer_id


class ShowPrice(models.Model):
    show = models.ForeignKey(Show, on_delete=models.CASCADE, related_name="prices")
    category_code = models.CharField(max_length=30)
    # Money is NEVER a float: 0.1 + 0.2 != 0.3 in binary floating point.
    amount = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=3, default="INR")

    class Meta:
        db_table = "show_prices"
        constraints = [
            models.UniqueConstraint(fields=["show", "category_code"], name="prices_one_per_category"),
            models.CheckConstraint(condition=Q(amount__gt=0), name="prices_amount_positive"),
        ]
