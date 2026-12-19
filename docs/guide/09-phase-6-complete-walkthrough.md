# 09 · Phase 6 — Everything Implemented, Endpoint by Endpoint

This chapter covers **every file and every endpoint** of the Event Service. For each endpoint you get:

**Request → who may call it → view code → service code → the real SQL → the real response → errors**

All requests, responses and SQL below were **captured from the running service** (real tokens from the User Service). IDs are shortened where they'd make lines too long.

> Concepts (ACID, locks, invariants) are explained in chapter 08. This chapter shows the code.

---

## Part A · The files

```
services/event_service/
├── config/settings.py        + "django.contrib.postgres", "events", pagination
├── config/urls.py            + path("api/v1/", include("events.urls"))
└── events/
    ├── models.py             7 tables + all constraints
    ├── migrations/0001_initial.py   creates tables + btree_gist extension
    ├── serializers.py        input checks + output shapes
    ├── services.py           business rules, transactions, locks   ← the heart
    ├── views.py              HTTP: permissions → serializer → service → response
    └── urls.py               11 URL routes
tests/
    ├── conftest.py           test keys + factories (make_venue, make_event, make_show)
    ├── test_venues.py        9 tests
    ├── test_events.py        11 tests
    ├── test_shows.py         15 tests
    └── test_concurrency.py   4 real-thread race tests
```

### What happens on every request
```
HTTP request
  → RequestIDMiddleware              (Phase 2: X-Request-ID)
  → URL match (events/urls.py)
  → View
      1. JWTAuthentication           (Phase 5: token → request.user = TokenUser(id, role))
      2. Permission classes          (role check: IsOrganizerOrAdmin, IsAdmin…)
      3. get_object()                (only for /{id} URLs: load from the "visible" queryset → 404 if hidden)
      4. Object permission           (IsOwnerOrAdmin: is this YOUR event? → 403)
      5. Serializer.is_valid()       (shape and range checks → 400)
      6. services.<function>()       (business rules, transaction, locks → 409/422)
      7. Output serializer           (model → JSON)
  → api_exception_handler            (Phase 2: every error becomes {"error":{code,message,details},"request_id"})
```

---

## Part B · Settings and URLs

📄 `config/settings.py` (what Phase 6 added)
```python
INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "django.contrib.postgres",   # ExclusionConstraint, range fields
    "rest_framework",
    "events",                    # Phase 6: venues, events, shows, prices
]
REST_FRAMEWORK = {
    ...
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.LimitOffsetPagination",
    "PAGE_SIZE": 50,
}
```

📄 `events/urls.py`
```python
urlpatterns = [
    path("categories", views.CategoryListCreateView.as_view()),
    path("venues", views.VenueListCreateView.as_view()),
    path("venues/<uuid:venue_id>", views.VenueDetailView.as_view()),
    path("events", views.EventListCreateView.as_view()),
    path("events/<uuid:event_id>", views.EventDetailView.as_view()),
    path("events/<uuid:event_id>/publish", views.EventPublishView.as_view()),
    path("events/<uuid:event_id>/cancel", views.EventCancelView.as_view()),
    path("events/<uuid:event_id>/shows", views.EventShowsView.as_view()),
    path("shows/<uuid:show_id>", views.ShowDetailView.as_view()),
    path("shows/<uuid:show_id>/publish", views.ShowPublishView.as_view()),
    path("shows/<uuid:show_id>/cancel", views.ShowCancelView.as_view()),
]
```
`<uuid:...>` only matches valid UUIDs, so `/events/abc` returns 404 before any code runs.

---

## Part C · Models and migration

📄 `events/models.py`. The full field-by-field reasoning and example rows are in the data-modeling discussion. The short version:

| Model | Table | Constraints |
|---|---|---|
| `Category` | categories | `slug` UNIQUE |
| `Venue` | venues | capacity > 0, latitude −90..90, longitude −180..180 |
| `VenueSection` | venue_sections | UNIQUE(venue, code) |
| `VenueRow` | venue_rows | UNIQUE(section, label), seat_from ≥ 1, seat_to ≥ seat_from |
| `Event` | events | status valid; published ⇒ published_at; cancelled ⇒ cancelled_at |
| `Show` | shows | ends > starts; status valid; published ⇒ published_at; **EXCLUDE overlap** |
| `ShowPrice` | show_prices | UNIQUE(show, category_code), amount > 0 |

Two helper methods on `Venue`:
```python
def category_codes(self) -> set[str]:            # {"PLATINUM", "GOLD"}, used by the price checks
    return set(self.sections.values_list("category_code", flat=True))

def compact_layout(self) -> list[dict]:           # used in responses; Phase 7 sends it to Booking
    return [{"section": s.code, "name": s.name, "category": s.category_code,
             "rows": [{"row": r.label, "from": r.seat_from, "to": r.seat_to} for r in s.rows.all()]}
            for s in self.sections.prefetch_related("rows").order_by("position")]
```
And one on `Show`, so the ownership permission works for shows too:
```python
@property
def organizer_id(self):
    return self.event.organizer_id
```

📄 `events/migrations/0001_initial.py`. Generated by `makemigrations`, plus **one line added by hand**:
```python
operations = [
    BtreeGistExtension(),          # CREATE EXTENSION IF NOT EXISTS btree_gist
    migrations.CreateModel(...),   # all tables, constraints, indexes
]
```
The exclusion constraint compares `venue_id` with `=` inside a GiST index, which needs `btree_gist`. Django can't know that, so we added it ourselves. It's a "trusted" extension, so the service's own DB user may create it.

---

## Part D · Every endpoint

### D1 · `POST /api/v1/categories`: create a category (admin)

**Request**
```json
{"slug": "music", "name": "Music"}
```

**View** (`CategoryListCreateView`)
```python
def get_permissions(self):
    return [AllowAny()] if self.request.method == "GET" else [IsAdmin()]

def create(self, request, *args, **kwargs):
    serializer = self.get_serializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    category = services.create_category(**serializer.validated_data)
    return Response(CategorySerializer(category).data, status=201)
```

**Serializer**: note the disabled validator:
```python
class CategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Category
        fields = ["id", "slug", "name"]
        extra_kwargs = {"slug": {"validators": []}}   # let the DB UNIQUE constraint decide (race-proof)
```

**Service**
```python
def create_category(*, slug: str, name: str) -> Category:
    try:
        with transaction.atomic():                 # savepoint, so the error doesn't break an outer tx
            return Category.objects.create(slug=slug, name=name)
    except IntegrityError as exc:
        raise ApiError("Category slug already exists.", code="category_exists", status_code=409) from exc
```

**SQL**
```sql
INSERT INTO categories (created_at, updated_at, id, slug, name) VALUES (now, now, '<uuid>', 'music', 'Music');
```

**Response 201**
```json
{"id": "378ace0b-7cc7-4306-acf8-956e2012abbb", "slug": "music", "name": "Music"}
```

**Errors (captured)**
| Case | Status | Body |
|---|---|---|
| Same slug again | 409 | `{"error":{"code":"category_exists","message":"Category slug already exists."}}` |
| Caller is an organizer | 403 | `permission_denied` |

### D2 · `GET /api/v1/categories`: anyone
Returns a plain list (`pagination_class = None`, because it's a short reference list): `[{"id": "...", "slug": "music", "name": "Music"}]`.

---

### D3 · `POST /api/v1/venues`: create a venue with its layout (organizer/admin)

**Request**
```json
{
  "name": "Chinnaswamy Arena", "city": "Bengaluru", "address": "MG Road, Bengaluru 560001",
  "latitude": "12.978900", "longitude": "77.599200",
  "sections": [
    {"code": "A", "name": "Floor", "category_code": "PLATINUM",
     "rows": [{"label": "1", "seat_from": 1, "seat_to": 50}, {"label": "2", "seat_from": 1, "seat_to": 50}]},
    {"code": "B", "name": "Balcony", "category_code": "GOLD",
     "rows": [{"label": "1", "seat_from": 1, "seat_to": 200}, {"label": "2", "seat_from": 1, "seat_to": 200}]}
  ]
}
```

**View**
```python
class VenueListCreateView(APIView):
    permission_classes = [IsOrganizerOrAdmin]

    def post(self, request):
        serializer = VenueCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        venue = services.create_venue(organizer_id=request.user.id, **serializer.validated_data)
        return Response(VenueSerializer(venue).data, status=201)
```

**Serializer checks:** section codes unique; row labels unique within a section; `seat_from` 1–10,000; `seat_to ≥ seat_from`; `category_code` matches `^[A-Z0-9_]{2,30}$`; at least one section and one row; latitude and longitude in range.

**Service**
```python
def create_venue(*, organizer_id, name, city, address="", latitude=None, longitude=None, sections) -> Venue:
    capacity = sum(r["seat_to"] - r["seat_from"] + 1 for s in sections for r in s["rows"])   # 500
    if capacity > MAX_VENUE_CAPACITY:
        raise BusinessRuleViolation(f"Venue capacity {capacity} exceeds {MAX_VENUE_CAPACITY}.",
                                    code="capacity_too_large")
    with transaction.atomic():
        venue = Venue.objects.create(organizer_id=organizer_id, name=name, city=city, address=address,
                                     latitude=latitude, longitude=longitude, capacity=capacity)
        for position, s in enumerate(sections):
            section = VenueSection.objects.create(venue=venue, code=s["code"], name=s.get("name", ""),
                                                  category_code=s["category_code"], position=position)
            VenueRow.objects.bulk_create(
                [VenueRow(section=section, label=r["label"], seat_from=r["seat_from"], seat_to=r["seat_to"])
                 for r in s["rows"]])
    return venue
```

**Real SQL: 7 statements**
```sql
BEGIN;
INSERT INTO venues (..., name, city, address, latitude, longitude, capacity) VALUES (..., 'Arena', 'Bengaluru', '', NULL, NULL, 500);
INSERT INTO venue_sections (venue_id, code, name, category_code, position) VALUES ('<venue>', 'A', 'Floor', 'PLATINUM', 0) RETURNING id;
INSERT INTO venue_rows (section_id, label, seat_from, seat_to)
    SELECT * FROM UNNEST('{5,5}'::bigint[], '{1,2}'::varchar[], '{1,1}'::int[], '{50,50}'::int[]) RETURNING id;
INSERT INTO venue_sections (...) VALUES ('<venue>', 'B', 'Balcony', 'GOLD', 1) RETURNING id;
INSERT INTO venue_rows (...) SELECT * FROM UNNEST('{6,6}'::bigint[], '{1,2}'::varchar[], '{1,1}'::int[], '{200,200}'::int[]) RETURNING id;
COMMIT;
```
The `UNNEST(...)` lines are how Django's `bulk_create` inserts **many rows in one statement**: each array is a column.

**Response 201**
```json
{"id": "3d5b7977-70f2-48fa-a433-90b2b66022ec", "organizer_id": "105e06a1-4100-4624-a9cb-126f15ce9256",
 "name": "Chinnaswamy Arena", "city": "Bengaluru", "address": "MG Road, Bengaluru 560001",
 "latitude": "12.978900", "longitude": "77.599200", "capacity": 500,
 "layout": [
   {"section": "A", "name": "Floor", "category": "PLATINUM", "rows": [{"row": "1", "from": 1, "to": 50}, {"row": "2", "from": 1, "to": 50}]},
   {"section": "B", "name": "Balcony", "category": "GOLD", "rows": [{"row": "1", "from": 1, "to": 200}, {"row": "2", "from": 1, "to": 200}]}],
 "created_at": "2026-12-19T18:02:22.206804Z"}
```

**Errors (captured)**
| Case | Status | Body |
|---|---|---|
| Row with `seat_from: 50, seat_to: 10` | 400 | `{"code":"validation_error","details":{"sections":{"0":{"rows":{"0":{"non_field_errors":["seat_to must be >= seat_from."]}}}}}}`. The details point to **section 0, row 0** |
| Customer token | 403 | `permission_denied` |
| No token | 401 | `not_authenticated` |
| Rows totalling over 100,000 seats | 422 | `capacity_too_large` |

### D4 · `GET /api/v1/venues` and `GET /api/v1/venues/{id}`
- **List** (organizer/admin): organizers see only their own (`.filter(organizer_id=request.user.id)`), admins see all. Paginated: `{"count": 1, "next": null, "previous": null, "results": [...]}`. Use `?limit=20&offset=40` to page.
- **Detail** (anyone): `RetrieveAPIView` with `AllowAny`. Same body as the create response.

---

### D5 · `POST /api/v1/events`: create a draft event (organizer/admin)

**Request**
```json
{"category_id": "378ace0b-…", "title": "Coldplay: Music of the Spheres",
 "performer": "Coldplay", "description": "World tour 2027"}
```

**Serializer**
```python
class EventCreateSerializer(serializers.Serializer):
    category_id = serializers.PrimaryKeyRelatedField(queryset=Category.objects.all(), source="category")
    title = serializers.CharField(max_length=200)
    description = serializers.CharField(required=False, allow_blank=True, default="")
    performer = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    # no organizer_id, no status: they can't be set by the client
```
`PrimaryKeyRelatedField` looks the category up: an unknown ID → 400 *"Invalid pk"*. `source="category"` hands the service a `Category` object, not an ID.

**Service + SQL**
```python
def create_event(*, organizer_id, category, title, description="", performer="") -> Event:
    return Event.objects.create(organizer_id=organizer_id, category=category, title=title,
                                description=description, performer=performer)
```
```sql
INSERT INTO events (created_at, updated_at, id, organizer_id, category_id, title, description, performer,
                    status, version, published_at, cancelled_at)
VALUES (now, now, '<uuid>', '<alice>', '<cat>', 'Coldplay', '', '', 'draft', 1, NULL, NULL);
```
It's a single statement, so no explicit transaction is needed (autocommit).

**Response 201**
```json
{"id": "d4541291-eb72-48e1-a139-c708a84a89c2", "organizer_id": "105e06a1-…",
 "category": {"id": "378ace0b-…", "slug": "music", "name": "Music"},
 "title": "Coldplay: Music of the Spheres", "description": "World tour 2027", "performer": "Coldplay",
 "status": "draft", "version": 1, "published_at": null, "cancelled_at": null,
 "created_at": "2026-12-19T18:02:22.234116Z", "updated_at": "2026-12-19T18:02:22.234130Z"}
```

### D6 · `GET /api/v1/events` and `GET /api/v1/events/{id}`
- **List** (organizer/admin): your own events, newest first. Filter with `?status=published`. Paginated.
- **Detail**: anyone for non-drafts; owner/admin only for drafts.

Draft visibility comes from the queryset, not from an `if` in the view:
```python
def visible_events(user):
    qs = Event.objects.select_related("category")
    if user is admin:
        return qs                                         # everything
    public = qs.exclude(status=Status.DRAFT)              # published + cancelled
    if user is authenticated:
        return public | qs.filter(organizer_id=user.id)   # + my own drafts
    return public
```
The view's `get_object()` searches **only inside this queryset**, so someone else's draft simply "doesn't exist" → 404.

Captured: anonymous `GET` on Alice's draft returns `404 {"error":{"code":"not_found","message":"Not found."}}`. Alice gets 200.

---

### D7 · `PATCH /api/v1/events/{id}`: edit with optimistic locking (owner)

**Request**: `version` is required, plus at least one field:
```json
{"version": 1, "title": "Coldplay: Music of the Spheres (Bengaluru)"}
```

**View**
```python
def patch(self, request, event_id):
    event = self.get_object()                          # 404 if hidden, 403 if not yours
    serializer = EventUpdateSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = dict(serializer.validated_data)
    version = data.pop("version")
    event = services.update_event(event_id=event.id, expected_version=version, changes=data)
    return Response(EventSerializer(event).data)
```

**Service**
```python
def update_event(*, event_id, expected_version: int, changes: dict) -> Event:
    now = timezone.now()
    updated = (Event.objects.filter(pk=event_id, version=expected_version)
               .exclude(status=Status.CANCELLED)
               .update(**changes, version=F("version") + 1, updated_at=now))
    current = Event.objects.get(pk=event_id)
    if updated == 0:
        if current.status == Status.CANCELLED:
            raise InvalidTransition("Cancelled events cannot be edited.")
        raise VersionConflict(details={"current_version": current.version})
    return current
```

**Real SQL**
```sql
UPDATE events SET title = 'Coldplay BLR', version = (version + 1), updated_at = now
 WHERE (id = '<event>' AND version = 1 AND NOT (status = 'cancelled'));
SELECT ... FROM events WHERE id = '<event>' LIMIT 21;
```
- `version = (version + 1)` is computed by PostgreSQL. That's what `F("version") + 1` turns into.
- The `WHERE ... version = 1` does the "has anyone changed it?" check in the same statement as the write.
- `.update()` doesn't trigger `auto_now`, so `updated_at` is set explicitly.

**Response 200**: same shape as create, with `"title": "Coldplay: Music of the Spheres (Bengaluru)"` and `"version": 2`.

**Error (captured)**: sending `version: 1` again:
```json
409 {"error": {"code": "version_conflict", "message": "The resource was modified by someone else. Reload and retry.",
               "details": {"current_version": 2}}}
```
Other errors: missing `version` → 400; only `version` with nothing to change → 400 *"Nothing to update."*; cancelled event → 409 `invalid_state_transition`; another organizer's *published* event → 403.

---

### D8 · `POST /api/v1/events/{id}/publish`: draft → published (owner)

No body.

**Service**
```python
def publish_event(*, event_id) -> Event:
    now = timezone.now()
    updated = Event.objects.filter(pk=event_id, status=Status.DRAFT).update(
        status=Status.PUBLISHED, published_at=now, version=F("version") + 1, updated_at=now)
    event = Event.objects.get(pk=event_id)
    if updated == 0 and event.status != Status.PUBLISHED:
        raise InvalidTransition(f"Cannot publish an event that is {event.status}.")
    return event
```

**Real SQL**
```sql
UPDATE events SET status = 'published', published_at = now, version = (version + 1), updated_at = now
 WHERE (id = '<event>' AND status = 'draft');
SELECT ... FROM events WHERE id = '<event>' LIMIT 21;
```

**Response 200**: `"status": "published", "version": 3, "published_at": "2026-12-19T18:02:22.256612Z"`.

**Calling it again (captured):** 200 with the same body and **still version 3**. The `WHERE status='draft'` matched nothing, so nothing changed. That's idempotency.

**After the event is cancelled (captured):** `409 invalid_state_transition`, *"Cannot publish an event that is cancelled."*

---

### D9 · `POST /api/v1/events/{id}/shows`: add a draft show (owner)

**Request** (captured; times sent in India time, +05:30):
```json
{"venue_id": "3d5b7977-…", "starts_at": "2027-01-18T19:30:00+05:30", "ends_at": "2027-01-18T22:30:00+05:30",
 "high_demand": true, "prices": [{"category_code": "PLATINUM", "amount": "9999.00"}]}
```

**Serializer**
```python
class ShowCreateSerializer(serializers.Serializer):
    venue_id = serializers.PrimaryKeyRelatedField(queryset=Venue.objects.all(), source="venue")
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField()
    high_demand = serializers.BooleanField(default=False)
    prices = PriceSerializer(many=True, allow_empty=False)    # amount ≥ 0.01, code like PLATINUM

    def validate_prices(self, prices):
        return _prices_to_dict(prices)                         # → {"PLATINUM": Decimal("9999.00")}; dupes → 400

    def validate(self, attrs):
        if attrs["ends_at"] <= attrs["starts_at"]:
            raise serializers.ValidationError({"ends_at": "Must be after starts_at."})
        return attrs
```

**Service**
```python
def create_show(*, event_id, venue, starts_at, ends_at, high_demand=False, prices) -> Show:
    with transaction.atomic():
        event = Event.objects.select_for_update().get(pk=event_id)        # lock the event (phantom guard)
        if event.status == Status.CANCELLED:
            raise InvalidTransition("Cannot add shows to a cancelled event.")
        if venue.organizer_id != event.organizer_id:
            raise BusinessRuleViolation("The venue must belong to the event's organizer.", code="venue_not_owned")
        if starts_at <= timezone.now():
            raise BusinessRuleViolation("A show must start in the future.", code="show_in_past")
        _validate_prices_against_venue(venue, prices)                      # unknown category → 422
        show = Show.objects.create(event=event, venue=venue, starts_at=starts_at, ends_at=ends_at,
                                   high_demand=high_demand)
        ShowPrice.objects.bulk_create([ShowPrice(show=show, category_code=c, amount=a) for c, a in prices.items()])
    return show
```

**Real SQL: 6 statements**
```sql
BEGIN;
SELECT ... FROM events WHERE id = '<event>' LIMIT 21 FOR UPDATE;            -- the lock
SELECT category_code FROM venue_sections WHERE venue_id = '<venue>';          -- {PLATINUM, GOLD}
INSERT INTO shows (..., starts_at, ends_at, status, high_demand, version, ...) VALUES (..., 'draft', true, 1, ...);
INSERT INTO show_prices (show_id, category_code, amount, currency)
    SELECT * FROM UNNEST('{<show>,<show>}'::uuid[], '{PLATINUM,GOLD}'::varchar[], '{9999.00,2499.00}'::numeric[], ...);
COMMIT;
```

**Response 201** (captured):
```json
{"id": "a0910415-…", "event_id": "d4541291-…",
 "venue": {"id": "3d5b7977-…", "name": "Chinnaswamy Arena", "city": "Bengaluru", "capacity": 500},
 "starts_at": "2027-01-18T14:00:00Z", "ends_at": "2027-01-18T17:00:00Z",
 "status": "draft", "high_demand": true, "version": 1,
 "prices": [{"category_code": "PLATINUM", "amount": "9999.00", "currency": "INR"}],
 "published_at": null, "cancelled_at": null}
```
**Notice the time:** you sent `19:30+05:30`, and you get back `14:00Z`. Same moment: 19:30 in India = 14:00 UTC. PostgreSQL stores `timestamptz` in UTC, and the API answers in UTC (`Z`). Clients convert to local time for display.

**Errors (captured)**
| Case | Status | Body |
|---|---|---|
| `starts_at` in the past | 422 | `{"code":"show_in_past","message":"A show must start in the future."}` |
| Price for `DIAMOND` (venue has none) | 422 | `{"code":"unknown_price_category","details":{"unknown":["DIAMOND"]}}` |
| Another organizer's venue | 422 | `venue_not_owned` |
| `ends_at` before `starts_at` | 400 | `validation_error` |
| `amount: "0.00"` | 400 | `validation_error` |
| Event cancelled | 409 | `invalid_state_transition` |

---

### D10 · `PATCH /api/v1/shows/{id}`: edit a draft show (owner)

**Request** (captured; adds the missing GOLD price):
```json
{"version": 1, "prices": [{"category_code": "PLATINUM", "amount": "9999.00"},
                          {"category_code": "GOLD", "amount": "2499.00"}]}
```
You can also send `starts_at`, `ends_at` or `high_demand`. `prices`, if given, **replaces** all prices.

**Service**
```python
def update_show(*, show_id, expected_version, changes, prices) -> Show:
    with transaction.atomic():
        event_id = Show.objects.values_list("event_id", flat=True).get(pk=show_id)
        Event.objects.select_for_update().get(pk=event_id)                                 # 1. lock event
        show = Show.objects.select_for_update(of=("self",)).select_related("venue").get(pk=show_id)  # 2. lock show
        if show.status != Status.DRAFT:
            raise InvalidTransition("Only draft shows can be edited; cancel and recreate instead.")
        if show.version != expected_version:
            raise VersionConflict(details={"current_version": show.version})
        for field, value in changes.items():
            setattr(show, field, value)
        if show.ends_at <= show.starts_at:   → 422 invalid_schedule
        if show.starts_at <= timezone.now(): → 422 show_in_past
        if prices is not None:
            _validate_prices_against_venue(show.venue, prices)
            _replace_prices(show, prices)          # DELETE old prices + bulk INSERT new
        show.version += 1                          # safe in Python: we hold the row lock
        show.save(update_fields=[*changes.keys(), "version", "updated_at"])
    return show
```
**Why is the version check different from D7?** Here we already **hold a lock** on the show, so reading `show.version` in Python and comparing is safe: nobody can change it underneath us. In D7 there's no lock, so the check has to live inside the UPDATE's `WHERE`.

**Real SQL** (a `high_demand` change, no prices):
```sql
BEGIN;
SELECT event_id FROM shows WHERE id = '<show>';
SELECT ... FROM events WHERE id = '<event>' FOR UPDATE;
SELECT ... FROM shows INNER JOIN venues ... WHERE shows.id = '<show>' FOR UPDATE OF shows;
UPDATE shows SET updated_at = now, high_demand = true, version = 2 WHERE id = '<show>';
COMMIT;
```
`FOR UPDATE OF shows`, from `of=("self",)`, locks the show but **not** the joined venue row.

**Response 200**: `"version": 2`, and now both prices are listed.

**Errors (captured)**: editing a *published* show:
```json
409 {"error": {"code": "invalid_state_transition", "message": "Only draft shows can be edited; cancel and recreate instead."}}
```
A stale `version` → 409 `version_conflict`.

---

### D11 · `POST /api/v1/shows/{id}/publish`: the most important endpoint (owner)

No body.

**Service**
```python
def publish_show(*, show_id) -> Show:
    now = timezone.now()
    with transaction.atomic():
        event_id = Show.objects.values_list("event_id", flat=True).get(pk=show_id)
        event = Event.objects.select_for_update().get(pk=event_id)                    # 1. event
        show = Show.objects.select_for_update(of=("self",)).select_related("venue").get(pk=show_id)  # 2. show

        if show.status == Status.PUBLISHED:  return show                              # idempotent
        if show.status == Status.CANCELLED:  raise InvalidTransition(...)              # 409
        if event.status != Status.PUBLISHED: raise BusinessRuleViolation(code="event_not_published")
        if show.starts_at <= now:            raise BusinessRuleViolation(code="show_in_past")
        missing = show.venue.category_codes() - set(show.prices.values_list("category_code", flat=True))
        if missing:
            raise BusinessRuleViolation(code="prices_incomplete", details={"missing": sorted(missing)})

        show.status, show.published_at = Status.PUBLISHED, now
        show.version += 1
        try:
            with transaction.atomic():                         # SAVEPOINT
                show.save(update_fields=["status", "published_at", "version", "updated_at"])
        except IntegrityError as exc:
            if _constraint_name(exc) == "shows_no_overlap_per_venue":
                raise VenueDoubleBooked() from exc             # 409
            raise
    return show
```

**Real SQL: 10 statements**
```sql
BEGIN;
SELECT event_id FROM shows WHERE id = '<show>';                                  -- find the parent (no lock)
SELECT ... FROM events WHERE id = '<event>' FOR UPDATE;                          -- lock 1: event
SELECT ... FROM shows JOIN venues ... WHERE shows.id = '<show>' FOR UPDATE OF shows;  -- lock 2: show
SELECT category_code FROM venue_sections WHERE venue_id = '<venue>';             -- what must be priced
SELECT category_code FROM show_prices WHERE show_id = '<show>';                  -- what is priced
SAVEPOINT s1;
UPDATE shows SET updated_at = now, status = 'published', version = 3, published_at = now WHERE id = '<show>';
RELEASE SAVEPOINT s1;                                                            -- the exclusion constraint passed
COMMIT;
```
The exclusion constraint is checked during that `UPDATE`. If another published show overlapped, PostgreSQL would raise an error there, Django would run `ROLLBACK TO SAVEPOINT s1`, and we'd answer 409.

**The real sequence we captured:**
1. Publish with only PLATINUM priced → `422 {"code":"prices_incomplete","details":{"missing":["GOLD"]}}`
2. PATCH to add GOLD (D10) → version 2
3. Publish → **200**, `"status": "published", "version": 3`
4. Create a second show 19:30 + 1h30 = 21:00 → 00:00, overlapping 19:30 → 22:30, then publish it:
   `409 {"code":"venue_double_booked","message":"Another published show already occupies this venue at that time."}`

---

### D12 · `POST /api/v1/shows/{id}/cancel` (owner)

```python
def cancel_show(*, show_id) -> Show:
    with transaction.atomic():
        event_id = Show.objects.values_list("event_id", flat=True).get(pk=show_id)
        Event.objects.select_for_update().get(pk=event_id)       # same lock order: event, then show
        show = Show.objects.select_for_update().get(pk=show_id)
        if show.status == Status.CANCELLED:
            return show                                          # idempotent
        show.status, show.cancelled_at = Status.CANCELLED, timezone.now()
        show.version += 1
        show.save(update_fields=["status", "cancelled_at", "version", "updated_at"])
    return show
```
A cancelled show no longer counts for the exclusion constraint (`WHERE status='published'`), so its time slot becomes free.

**Error (captured)**: a customer trying to cancel Alice's published show:
`403 {"code":"permission_denied","message":"You can only manage your own resources."}`. It's 403, not 404, because the show is public. An admin succeeds.

---

### D13 · `POST /api/v1/events/{id}/cancel`: cancel the event and all its shows (owner)

```python
def cancel_event(*, event_id) -> Event:
    now = timezone.now()
    with transaction.atomic():
        event = Event.objects.select_for_update().get(pk=event_id)
        if event.status == Status.CANCELLED:
            return event                                                       # idempotent
        event.status, event.cancelled_at = Status.CANCELLED, now
        event.version += 1
        event.save(update_fields=["status", "cancelled_at", "version", "updated_at"])
        Show.objects.filter(event=event).exclude(status=Status.CANCELLED).update(
            status=Status.CANCELLED, cancelled_at=now, version=F("version") + 1, updated_at=now)
    return event
```

**Real SQL: 5 statements, one transaction**
```sql
BEGIN;
SELECT ... FROM events WHERE id = '<event>' FOR UPDATE;
UPDATE events SET updated_at = now, status = 'cancelled', version = 4, cancelled_at = now WHERE id = '<event>';
UPDATE shows SET status = 'cancelled', cancelled_at = now, version = (version + 1), updated_at = now
 WHERE (event_id = '<event>' AND NOT (status = 'cancelled'));         -- ALL shows in one statement
COMMIT;
```

**Captured result:** event `"status": "cancelled", "version": 4`. Listing its shows afterwards shows both as `"status": "cancelled"`. The published one went from version 3 to 4.

---

### D14 · `GET /api/v1/events/{id}/shows` and `GET /api/v1/shows/{id}`
```python
def get(self, request, event_id):
    event = self.get_object()
    shows = services.visible_shows(request.user).filter(event=event).order_by("starts_at")
    return Response(ShowSerializer(shows, many=True).data)
```
- The public sees published (and cancelled) shows of non-draft events.
- The owner sees all of them, drafts included.
- `visible_shows()` uses `select_related("event", "venue")` and `prefetch_related("prices")`, so listing 20 shows takes **3 queries** (shows+event+venue, then all prices), not 1 + 20 + 20. Avoiding that **N+1 query problem** is a common interview topic.

---

## Part E · How the views share code

📄 `events/views.py`
```python
class _EventObjectMixin:
    owner_field = "organizer_id"         # IsOwnerOrAdmin compares obj.organizer_id with the caller's id
    lookup_url_kwarg = "event_id"

    def get_queryset(self):
        return services.visible_events(self.request.user)     # drafts of others are invisible → 404

    def get_permissions(self):
        if self.request.method == "GET":
            return [AllowAny()]
        return [IsAuthenticated(), IsOwnerOrAdmin()]           # writes: must be the owner (or admin)


class EventPublishView(_EventObjectMixin, generics.GenericAPIView):
    def post(self, request, event_id):
        event = services.publish_event(event_id=self.get_object().id)
        return Response(EventSerializer(event).data)
```
`get_object()` does three things in order:
1. Searches the visible queryset. Not found → **404**.
2. Runs `IsOwnerOrAdmin.has_object_permission()`. Not yours → **403**.
3. Returns the object.

So every write endpoint gets the same security in one line. The show views reuse the mixin with `visible_shows()` and the `Show.organizer_id` property.

## Part F · The error classes

📄 `events/services.py`
```python
class InvalidTransition(ApiError):      status_code = 409; default_code = "invalid_state_transition"
class VersionConflict(ApiError):        status_code = 409; default_code = "version_conflict"
class VenueDoubleBooked(ApiError):      status_code = 409; default_code = "venue_double_booked"
class BusinessRuleViolation(ApiError):  status_code = 422; default_code = "business_rule_violation"
```
Services just `raise` them. Phase 2's `api_exception_handler` turns them into the standard JSON shape. Views never build error responses by hand.

`_constraint_name(exc)` reads `exc.__cause__.diag.constraint_name`, which psycopg provides, to tell *which* constraint failed. Only `shows_no_overlap_per_venue` becomes `venue_double_booked`. Any other integrity error is re-raised unchanged rather than hidden.

---

## Part G · Tests

| File | Tests | Covers |
|---|---|---|
| `test_venues.py` | 9 | Capacity math, owner from token, 401/403, every layout validation, 422 capacity, **atomic rollback**, list scoping, public detail, DB CHECK without the API |
| `test_events.py` | 11 | Categories (admin-only, 409 duplicate), draft defaults, customers blocked, **404 for others' drafts**, 403 on public events, list scoping, idempotent publish, cascade cancel, terminal cancelled state, **optimistic locking**, PATCH validation |
| `test_shows.py` | 15 | Create with prices, venue ownership, past/unknown category/zero price, publish rules (event published, all categories priced), idempotent publish, **overlap rejected**, back-to-back allowed, drafts/cancelled don't block, published immutable, draft edit + stale version, visibility, owner-only cancel |
| `test_concurrency.py` | 4 | Real threads on PostgreSQL: overlapping publishes (one wins), 8 simultaneous publishes (one transition), two editors (one conflict), cancel vs publish (never a published show under a cancelled event) |

Run: `docker compose exec event-service pytest -q` → **57 passed**.

## Part H · Improvements made after reading the real SQL

Capturing the SQL showed two wasteful spots, both fixed:
1. **`update_show` updated every column** (`show.save()` without `update_fields`), so changing `high_demand` rewrote 12 columns. Now it writes only the changed fields plus `version` and `updated_at`.
2. **`create_show` ran `DELETE FROM show_prices`** for a brand-new show, which can't have prices yet. Now it does a single bulk INSERT.

**Lesson:** look at the SQL your ORM generates. In Django, `CaptureQueriesContext`, `connection.queries` with DEBUG, or the Django Debug Toolbar show you exactly what runs.
