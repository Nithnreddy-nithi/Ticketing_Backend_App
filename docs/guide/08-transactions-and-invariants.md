# 08 · Phase 6 — The Event Service, Explained

📁 Code: `services/event_service/events/` · Tests: `services/event_service/tests/`

We follow an organizer, **Alice**, as she sets up a concert. At each step we look at the code that runs, and explain the backend concept it uses (💡 boxes) right where it appears.

```
Alice:  create venue → create event → edit event → publish event → add show → publish show → (maybe) cancel
Code:   create_venue   create_event   update_event   publish_event   create_show   publish_show     cancel_event
```
All of these live in **`events/services.py`**. Views only check permissions and call them.

---

## Step 0 · The tables

📄 `events/models.py`

```
Category 1──* Event 1──* Show *──1 Venue 1──* VenueSection 1──* VenueRow
                          └──* ShowPrice
```

| Table | Key fields | Notes |
|---|---|---|
| `categories` | `slug` (unique), `name` | Music, Comedy… created by admins |
| `venues` | `organizer_id`, `name`, `city`, `capacity` | `capacity` = total seats, computed once |
| `venue_sections` | `code` ("A"), `category_code` ("PLATINUM") | The category decides the price |
| `venue_rows` | `label` ("1"), `seat_from`, `seat_to` | Row 1, seats 1–40 |
| `events` | `organizer_id`, `title`, `status`, `version` | The concert itself |
| `shows` | `event`, `venue`, `starts_at`, `ends_at`, `status`, `version` | One date and time of the concert |
| `show_prices` | `show`, `category_code`, `amount` | PLATINUM = ₹4999 for this show |

**`organizer_id` is a plain UUID, not a foreign key.** Users live in another service's database. We store the ID, but we can't join to it or let the database check it. That's the "each service owns its data" rule from Phase 1.

### 💡 Business invariants
An **invariant** is a rule that must *always* be true, whatever happens: two requests at once, a crash halfway, a bug in new code.

Some rules are simple enough for the **database to enforce itself**. These are written in `Meta.constraints`:

```python
models.CheckConstraint(condition=Q(ends_at__gt=F("starts_at")), name="shows_ends_after_start")
models.CheckConstraint(condition=Q(amount__gt=0), name="prices_amount_positive")
models.UniqueConstraint(fields=["show", "category_code"], name="prices_one_per_category")
```

| Constraint type | Checks | Example from our tables |
|---|---|---|
| `CHECK` | Something about **one row** | Show ends after it starts; price > 0; `seat_to ≥ seat_from` |
| `UNIQUE` | No two rows share a value | One price per category per show; one section "A" per venue |
| `FOREIGN KEY` + `on_delete` | The referenced row exists | `Show.venue` uses **PROTECT**: you can't delete a venue that has shows |
| `EXCLUDE` | No two rows "clash" | No overlapping published shows at a venue (Step 6) |

**Why bother, if the API already validates?** The API isn't the only way data gets written: there are scripts, bulk imports, future code and bugs. The database is the last line of defence. Test `test_database_rejects_inverted_seat_range_even_without_the_api` writes directly to the model, skipping the API, and the database still refuses.

Other rules can't be database constraints. We'll meet them in each step.

---

## Step 1 · Alice creates a venue

`POST /api/v1/venues` → `VenueListCreateView.post` → `services.create_venue()`

```json
{"name": "Chinnaswamy Arena", "city": "Bengaluru",
 "sections": [
   {"code": "A", "category_code": "PLATINUM", "rows": [{"label": "1", "seat_from": 1, "seat_to": 100}]},
   {"code": "B", "category_code": "GOLD",     "rows": [{"label": "1", "seat_from": 1, "seat_to": 400}]}]}
```

**What happens:**
1. The **serializer** checks the shape: section codes unique, row labels unique, `seat_to ≥ seat_from`, category codes like `PLATINUM`.
2. The service adds up the seats: 100 + 400 = **capacity 500**. Over 100,000 → `422 capacity_too_large`.
3. It writes the venue, 2 sections and 2 rows **inside one transaction**:

```python
with transaction.atomic():
    venue = Venue.objects.create(..., capacity=capacity)
    for s in sections:
        section = VenueSection.objects.create(...)
        VenueRow.objects.bulk_create([...])
```

### 💡 Transactions and ACID
A **transaction** turns several statements into one unit: `BEGIN … COMMIT`, or `ROLLBACK` if anything fails. In Django, `with transaction.atomic():` commits on normal exit and rolls back on an exception.

ACID is what a transaction promises. Here's what each letter means **for this step**:

| | Meaning | Here |
|---|---|---|
| **A**tomic | All or nothing | If row #2 fails, the venue and section #1 are undone too. No half-built venue ever exists. |
| **C**onsistent | Constraints hold at commit | A row with `seat_to < seat_from` makes the whole transaction fail |
| **I**solated | Others don't see unfinished work | Nobody can read the venue while its sections are still being written |
| **D**urable | Committed = survives a crash | PostgreSQL writes to its log on disk before saying "committed" |

Test `test_venue_creation_is_atomic` makes the second `bulk_create` throw an error on purpose, then checks that **zero** venues exist.

**Why is the layout never editable?** Phase 10's Booking Service will create one seat row per seat from this layout. If Alice could change it after tickets were sold, seats would vanish under buyers. So there's no edit endpoint: a new layout means a new venue. This also keeps `capacity` correct forever. It's a copy of the row totals (*denormalised*), and copies are only safe when the source can't change.

---

## Step 2 · Alice creates an event

`POST /api/v1/events` → `services.create_event()`

```json
{"category_id": "…", "title": "Coldplay: Music of the Spheres"}
```
The result is `status: draft, version: 1`.

**Who owns it?** The view passes `organizer_id=request.user.id`, the user ID **from the token**. The create serializer has **no** `organizer_id` or `status` field, so if Alice sends `"organizer_id": "<Bob's id>"` or `"status": "published"`, it's ignored. (This kind of attack is called **mass assignment**.) Test: `test_create_event_is_draft_owned_by_caller`.

**Who can see a draft?** Only Alice and admins. Everyone else gets **404**, not 403. A 403 would confirm "this draft exists". This filtering lives in `services.visible_events()`, and every view loads objects through it.

---

## Step 3 · Alice edits the event (while her colleague does too)

`PATCH /api/v1/events/{id}` with `{"version": 1, "title": "New title"}` → `services.update_event()`

Alice and her colleague Bob both open the edit page and both see **version 1**. Alice saves first. Then Bob saves.

Without protection, Bob's save would **silently overwrite** Alice's change. That's called a **lost update**.

```python
updated = Event.objects.filter(pk=event_id, version=expected_version).update(
    **changes, version=F("version") + 1)
if updated == 0:
    raise VersionConflict(details={"current_version": current.version})   # 409
```

### 💡 Optimistic locking
- Every row has a `version`. The client sends back the version it **read**.
- The UPDATE only matches if the version is unchanged: `WHERE id = ? AND version = ?`.
- Alice's save matches (1 → 2). Bob's says `version = 1`, matches **0 rows**, and gets `409 version_conflict` with `current_version: 2`. His app reloads and he re-applies his edit.

**"Optimistic"** because we hold no lock while people edit: we assume conflicts are rare and *detect* them at save time. Locking the row for the minutes someone spends typing would block everyone else.

**`F("version") + 1`** makes the database compute `version = version + 1`. Reading `event.version` into Python and writing back `version + 1` would itself be a lost-update bug.

Tests: `test_patch_with_stale_version_is_rejected_not_overwritten`, and a threaded version in `test_concurrency.py`.

---

## Step 4 · Alice publishes the event (and double-clicks)

`POST /api/v1/events/{id}/publish` → `services.publish_event()`

```python
updated = Event.objects.filter(pk=event_id, status="draft").update(
    status="published", published_at=now, version=F("version") + 1)
```
That's SQL: `UPDATE events SET status='published' … WHERE id = ? AND status = 'draft'`

### 💡 Compare-and-set (atomic conditional update)
The **check** ("is it still a draft?") and the **change** happen in **one statement**, so nothing can sneak in between.

Alice double-clicks, so two requests arrive together:
1. Request 1 updates the row, and PostgreSQL **locks that row** until it commits.
2. Request 2 tries to update the same row and **waits**.
3. Request 1 commits. PostgreSQL re-checks Request 2's `WHERE status='draft'` against the new row: it's now `published`, so **0 rows** change.
4. Request 2 sees the event is already published and returns success.

Result: published **once**, version 1 → **2**, never 3. Test: `test_concurrent_publish_of_same_event_transitions_exactly_once` (8 threads).

### 💡 Isolation level (what "re-checks the new row" relies on)
PostgreSQL's default is **Read Committed**: each statement sees only committed data, and a waiting UPDATE re-reads the row once the lock is free. Stricter levels (Repeatable Read, Serializable) prevent more anomalies, but make the database abort transactions that the caller must then retry. We stay on Read Committed and use precise tools (this one, locks, constraints) exactly where needed. That's a common production choice and a good interview answer.

### 💡 Idempotency
Publishing an already-published event returns **200 with the same result**, not an error. Networks fail and clients retry; a retry must be safe. The same goes for cancelling twice.

### 💡 State machine
```
draft ──publish──► published ──cancel──► cancelled
  └────────────── cancel ─────────────────┘
```
Any other move (publish a cancelled event, edit a cancelled event) → `409 invalid_state_transition`. Two CHECK constraints back it up: a published row must have `published_at`, and a cancelled row must have `cancelled_at`.

---

## Step 5 · Alice adds a show

`POST /api/v1/events/{id}/shows` → `services.create_show()`

```json
{"venue_id": "…", "starts_at": "2027-01-18T19:30:00+05:30", "ends_at": "2027-01-18T22:30:00+05:30",
 "prices": [{"category_code": "PLATINUM", "amount": "4999.00"}, {"category_code": "GOLD", "amount": "1499.00"}]}
```

```python
with transaction.atomic():
    event = Event.objects.select_for_update().get(pk=event_id)   # lock the EVENT row
    if event.status == "cancelled":            → 409
    if venue.organizer_id != event.organizer_id: → 422 venue_not_owned
    if starts_at <= now:                        → 422 show_in_past
    unknown price categories?                   → 422 unknown_price_category
    create show + prices
```

**Rules that can't be database constraints:**
- *"Starts in the future"* depends on **now**. CHECK constraints must give the same answer forever, so they can't use `now()`.
- *"Venue belongs to the same organizer"* and *"prices match the venue's categories"* look at **other tables**. A CHECK sees only one row.

So these live in the service, under a lock.

### 💡 Pessimistic locking (`SELECT … FOR UPDATE`)
`select_for_update()` locks the event row until the transaction ends. Anyone else who tries to lock it **waits**.

**Why lock the event when we're adding a show?** Imagine Bob cancels the event at the same moment:
```
Alice: reads event → "published" ✔ → inserts a new show
Bob:   cancels event → UPDATE shows SET cancelled WHERE event = E
```
Bob's UPDATE can't see Alice's new show: it doesn't exist yet when his statement runs. A row that appears later like this is called a **phantom**. You can't lock a row that doesn't exist, so we lock the **parent** (the event) instead. Alice and Bob now take turns: either the show exists before the cancel (and gets cancelled with the rest), or Alice sees "cancelled" and gets an error.

### 💡 Money
Prices are `Decimal`, never `float`: in floating point, `0.1 + 0.2 = 0.30000000000000004`. In JSON we send them as strings like `"4999.00"`.

---

## Step 6 · Alice publishes the show (the most important step)

`POST /api/v1/shows/{id}/publish` → `services.publish_show()`

```python
with transaction.atomic():
    event = Event.objects.select_for_update().get(pk=show.event_id)        # 1. lock event
    show  = Show.objects.select_for_update(of=("self",)).get(pk=show_id)    # 2. lock show
    already published?                    → return it (idempotent)
    cancelled?                            → 409
    event not published?                  → 422 event_not_published
    starts in the past?                   → 422 show_in_past
    any venue category without a price?   → 422 prices_incomplete {"missing": ["GOLD"]}
    show.status = "published"
    try:
        with transaction.atomic():        # savepoint
            show.save()
    except IntegrityError:                → 409 venue_double_booked
```

### 💡 Lock ordering and deadlocks
Every function locks the **event first, then the show**. Why does order matter?
```
T1 locks Event, waits for Show
T2 locks Show,  waits for Event   → both wait forever = DEADLOCK
```
PostgreSQL detects this after about 1 second and kills one of the transactions. Always locking in the same order makes it impossible.

### 💡 The double-booking problem (write skew) and the exclusion constraint
Rule: **two published shows can't overlap at the same venue.**

You might try to check in code: *"is there a published show at this venue overlapping 19:30–22:30? No → publish."* That breaks under concurrency:
```
Alice publishes show A (19:30–22:30): checks → none found → publishes
Bob   publishes show B (20:00–23:00): checks → none found → publishes   (at the same moment)
```
Both checked, both wrote **different rows**, so locking a row doesn't help (they're different rows). Both commit, and the venue is double-booked. This anomaly is called **write skew**.

**Our fix:** let PostgreSQL enforce it with an **exclusion constraint**:
```sql
EXCLUDE USING gist (
    venue_id WITH =,                                  -- same venue
    tstzrange(starts_at, ends_at, '[)') WITH &&      -- and the time ranges overlap (&&)
) WHERE (status = 'published')                        -- only published shows count
```
- The database refuses the second show **no matter the timing**: the second transaction waits for the first, then fails.
- `'[)'` is a **half-open range**: the start is included, the end is not. A show ending at 22:30 and the next starting at 22:30 don't overlap.
- `WHERE status='published'` means drafts and cancelled shows may overlap freely.
- It needs the `btree_gist` PostgreSQL extension. Our migration creates it.

Tests:
- `test_overlapping_published_shows_at_same_venue_are_impossible`
- `test_back_to_back_shows_do_not_overlap_half_open_range`
- **`test_two_overlapping_shows_published_concurrently_only_one_wins`**: two threads at the same instant, two different events (so no shared lock). Exactly one wins.

### 💡 Savepoint
When a constraint fails, PostgreSQL marks the whole transaction as broken. The inner `with transaction.atomic()` creates a **savepoint**, so we can roll back just the failed save, turn the error into a clean `409 venue_double_booked`, and leave the show as a draft.

### Why a published show is frozen
After publishing, `update_show` refuses changes (`409`). In Phase 10, Booking builds seat inventory from the time, layout and prices, and tickets get sold. Changing them afterwards would break those bookings. To change a show: cancel it and create a new one.

---

## Step 7 · Alice cancels the event

`POST /api/v1/events/{id}/cancel` → `services.cancel_event()`

```python
with transaction.atomic():
    event = Event.objects.select_for_update().get(pk=event_id)
    if already cancelled: return event                       # idempotent
    event.status = "cancelled"; event.save()
    Show.objects.filter(event=event).exclude(status="cancelled").update(status="cancelled", ...)
```
The event and **all** its shows are cancelled in **one transaction**. Nobody can ever see "event cancelled but a show still on sale".

Combined with Step 5's lock, this guarantees the rule *"a cancelled event never has a published show"*. Test `test_cancel_event_racing_publish_show_never_leaves_a_published_show` races cancel against publish 5 times, and the rule holds every time.

---

## Who can do what (`events/views.py`)

| Endpoint | Who |
|---|---|
| `GET /categories`, `GET /venues/{id}` | Anyone |
| `POST /categories` | Admin |
| `POST /venues`, `POST /events`, `GET /venues`, `GET /events` | Organizer or admin (lists show only your own) |
| `GET /events/{id}`, `GET /shows/{id}` | Anyone if published; owner/admin if draft (others get 404) |
| `PATCH`, `publish`, `cancel`, `POST …/shows` | Owner or admin |

Every object is loaded with `get_object()` from the "visible" list, and then **`IsOwnerOrAdmin`** checks ownership. Changing the ID in the URL to someone else's event gives **404** (a draft) or **403** (a published event). This prevents **IDOR** (Insecure Direct Object Reference).

## Error codes

| Status | Meaning | Examples |
|---|---|---|
| 400 | Bad input format | Missing field, `seat_to < seat_from` |
| 404 | Not found, or not visible to you | Someone else's draft |
| 409 | Clashes with the current state | `version_conflict`, `invalid_state_transition`, `venue_double_booked` |
| 422 | Valid input, but breaks a business rule | `prices_incomplete`, `show_in_past`, `venue_not_owned` |

---

## A bug the tests caught

`Category.slug` is unique. DRF's `ModelSerializer` automatically added a **"does this slug exist?" query before inserting**. That's the same check-then-act race as duplicate registration in Phase 3, and it returned 400 instead of our 409. We removed that validator (`extra_kwargs = {"slug": {"validators": []}}`), so the database's UNIQUE constraint decides, which is race-proof.

---

## What's missing: talking to other services (Phase 7)

When Alice publishes a show, only the Event Service's database knows. **Search** should index it and **Booking** should create the seats, but nobody tells them yet.

### 💡 Synchronous vs asynchronous communication
- **Sync (REST):** Event calls Booking and waits. If Booking is down, publishing fails. The two services are tied together in time.
- **Async (messages via RabbitMQ):** Event announces "show published". Booking and Search process it when they can. If Booking is down, the message waits. It's **eventually consistent**: Booking catches up a few seconds later.

We'll use async messages for "something happened" notifications.

### 💡 The dual-write problem
The obvious code:
```python
show.save()            # 1. saved to the database
rabbitmq.publish(...)  # 2. crash here → message LOST forever
```
Swapping the order is just as bad: publish, then the save fails, and everyone hears about a show that doesn't exist. Two separate systems can't be written atomically, and a distributed transaction (2PC) across them is slow and fragile. RabbitMQ doesn't support it anyway.

**Phase 7's fix, the transactional outbox:** write the message into an `outbox` **table** in the *same transaction* as the show. A background worker then sends it to RabbitMQ. One transaction covers both, so nothing is lost. Messages might occasionally be sent twice, so receivers must ignore duplicates, and the `version` column you saw in Step 3 lets them ignore out-of-date messages.

The code already marks the spots: `# Phase 7: write show.published to the outbox` in `publish_event` and `publish_show`.

---

## Tests that prove each rule

| Rule | Test |
|---|---|
| Venue is all-or-nothing | `test_venue_creation_is_atomic` |
| DB refuses bad rows even without the API | `test_database_rejects_inverted_seat_range_even_without_the_api` |
| Owner comes from the token | `test_create_event_is_draft_owned_by_caller` |
| Drafts are private (404) | `test_drafts_are_invisible_to_others_404_not_403` |
| No lost updates | `test_patch_with_stale_version_is_rejected_not_overwritten`, `test_concurrent_edits_with_same_version_one_wins_one_conflicts` |
| Publish once, idempotent | `test_concurrent_publish_of_same_event_transitions_exactly_once` |
| All categories priced | `test_every_seat_category_must_be_priced_before_publish` |
| No overlap, even concurrently | `test_two_overlapping_shows_published_concurrently_only_one_wins` |
| Cancel cascades | `test_cancel_cascades_to_all_shows_atomically` |
| Cancel vs publish race | `test_cancel_event_racing_publish_show_never_leaves_a_published_show` |

Run them: `docker compose exec event-service pytest -q`

---

## Interview corner (each answer points to this phase's code)

1. **What is a transaction? Explain ACID.** Step 1: venue creation.
2. **How do you stop two users overwriting each other's edits?** Step 3: optimistic locking with `version`.
3. **How do you make a state change safe when two requests arrive together?** Step 4: compare-and-set.
4. **What's PostgreSQL's default isolation level, and why keep it?** Step 4.
5. **What is idempotency, and why does `publish` need it?** Step 4.
6. **Optimistic vs pessimistic locking: when do you use which?** Step 3 vs Step 5.
7. **What is a phantom, and how do you protect against it?** Step 5: lock the parent row.
8. **How do you prevent deadlocks?** Step 6: same lock order everywhere.
9. **What is write skew? Why don't row locks stop it? How do you fix it?** Step 6: exclusion constraint.
10. **Which rules can't be DB constraints, and why?** Step 5: time-based and cross-table rules.
11. **How do you store money?** Step 5: Decimal.
12. **404 vs 403 for someone else's resource?** "Who can do what".
13. **409 vs 422?** Error codes.
14. **Sync vs async between services? What is the dual-write problem?** The last section.

---

## Try it yourself
1. In `create_show`, change `select_for_update().get(...)` to a plain `.get(...)`. Write a test that races `create_show` against `cancel_event`. Can you end up with a draft show under a cancelled event?
2. In `update_event`, replace `F("version") + 1` with `current.version + 1` (read first, then write). Explain how two writers could both "succeed".
3. Remove the exclusion constraint and add a Python check instead ("is there an overlapping published show? then error"). Run the concurrent overlap test 20 times. How often are *both* published, and why?
