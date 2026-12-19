# 08 · Transactions, Concurrency & Business Invariants (Phase 6)

📁 Code: `services/event_service/events/` · Tests: `services/event_service/tests/`

This chapter is the core of backend interviews. Every concept is shown **in our own code**.

---

## Part 1 — Business invariants

An **invariant** is a rule that must be true **always**, no matter how many requests run at the same time, or which one crashes halfway.

### The Event Service invariants and where each is enforced

| # | Invariant | Enforced by | Why there |
|---|---|---|---|
| 1 | A show ends after it starts | `CHECK (ends_at > starts_at)` | One row, deterministic → DB |
| 2 | Prices are > 0 | `CHECK (amount > 0)` | One row → DB |
| 3 | One price per category per show | `UNIQUE (show, category_code)` | Uniqueness → DB |
| 4 | Seat range valid (`seat_to ≥ seat_from ≥ 1`) | `CHECK` | One row → DB |
| 5 | Published ⇒ `published_at` is set | `CHECK (NOT published OR published_at IS NOT NULL)` | One row → DB |
| 6 | **No two published shows overlap at a venue** | `EXCLUDE USING gist (...)` | Spans **many rows**, must be race-proof → DB |
| 7 | Status only moves `draft → published → cancelled` (or `draft → cancelled`) | conditional UPDATE / row lock | Depends on current state → app + lock |
| 8 | A show can be published only if its event is published | `publish_show` under lock | Spans 2 tables → app + lock |
| 9 | Every seat category of the venue has a price before publish | `publish_show` under lock | Spans 3 tables → app + lock |
| 10 | A show starts in the future | service check | Depends on **now()** → can't be a CHECK |
| 11 | Venue must belong to the event's organizer | `create_show` | Cross-row, tenant rule → app |
| 12 | Cancelling an event cancels all its shows | `cancel_event` in one transaction | Multi-row cascade → transaction |
| 13 | A cancelled event never has a published show | event row lock in both paths | Race between two use-cases → lock ordering |
| 14 | Published show is immutable | `update_show` refuses non-drafts | Booking depends on it → app |
| 15 | Venue layout immutable; `capacity` = sum of rows | no edit endpoint; computed once in a transaction | Denormalisation safety |
| 16 | Owner is always the caller | `organizer_id = request.user.id`, never from the body | Security → app |

### The golden rule
> **Enforce each invariant at the lowest layer that can enforce it.**

- **Database constraints** can't be bypassed. They hold for raw SQL, bulk imports, future code and concurrent requests.
- **Application checks** give nice error messages, and handle rules the DB can't express (time, multiple tables, external state).
- Often you want **both**: the serializer checks `ends_at > starts_at` for a friendly 400, and the CHECK constraint guarantees it.

**Why can't "starts in the future" be a CHECK constraint?** PostgreSQL requires CHECK expressions to be *immutable*, giving the same answer forever for the same row. `now()` changes, so a row valid today would be "invalid" tomorrow.

---

## Part 2 — ACID

A **transaction** groups statements into one unit. ACID describes what that unit guarantees:

| Letter | Meaning | Our example |
|---|---|---|
| **A**tomicity | All or nothing | `create_venue`: venue + sections + rows. If row #2 fails, **no** venue exists. (Test: `test_venue_creation_is_atomic` injects a failure halfway.) |
| **C**onsistency | Moves the DB from one valid state to another; constraints hold at commit | A transaction that would create overlapping published shows is rejected |
| **I**solation | Concurrent transactions don't see each other's half-done work | While `cancel_event` runs, others never see "event cancelled but shows still published" |
| **D**urability | Once committed, it survives crashes | PostgreSQL writes to the WAL (write-ahead log) and fsyncs before confirming COMMIT |

### Transactions in Django

```python
from django.db import transaction

with transaction.atomic():          # BEGIN
    ...                             # statements
                                    # normal exit  → COMMIT
                                    # exception    → ROLLBACK
```

- **Nested `atomic()` = savepoint.** It can roll back only the inner part.
  ```python
  with transaction.atomic():                  # outer transaction
      ...
      try:
          with transaction.atomic():          # SAVEPOINT
              show.save()                     # may violate the exclusion constraint
      except IntegrityError:
          raise VenueDoubleBooked()           # outer tx still usable
  ```
  After an error, PostgreSQL marks the transaction as failed ("current transaction is aborted"). Rolling back to the savepoint recovers it.
- **Autocommit:** outside `atomic()`, Django commits each statement on its own.
- **`transaction.on_commit(fn)`** runs `fn` only **after** a successful commit. It's useful for side effects like sending an email. (Phase 7 explains why it's *still not enough* for publishing events, and why we use an outbox instead.)
- ⚠️ **An exception inside `atomic()` undoes everything inside it**, including writes you wanted to keep. See the Phase 4 refresh-token bug in chapter 03.

---

## Part 3 — Isolation levels and anomalies

"I" in ACID isn't all-or-nothing. SQL defines levels, each preventing more **anomalies**:

| Anomaly | What happens |
|---|---|
| **Dirty read** | You read data another transaction hasn't committed yet (and may roll back) |
| **Non-repeatable read** | You read a row twice in one transaction and get different values |
| **Phantom read** | You run the same query twice and *new rows* appear |
| **Lost update** | Two transactions read-modify-write the same row, and one overwrites the other |
| **Write skew** | Two transactions each check a condition, then write *different* rows; together they break a rule |

| Level | Dirty | Non-repeatable | Phantom | PostgreSQL notes |
|---|---|---|---|---|
| Read Uncommitted | (prevented in PG) | possible | possible | Behaves as Read Committed in PG |
| **Read Committed** | ✅ prevented | possible | possible | **PostgreSQL's default** (ours) |
| Repeatable Read | ✅ | ✅ | ✅ in PG (snapshot) | Can fail with a serialization error → retry |
| Serializable | ✅ | ✅ | ✅ | Also prevents write skew (SSI); more retries |

### How PostgreSQL does it: MVCC
PostgreSQL keeps **multiple versions** of a row. Readers see a snapshot and **never block writers**; writers never block readers. Writers block only other **writers of the same row**.

In **Read Committed**, each *statement* sees data committed before that statement started. When an `UPDATE` waits for another transaction's row lock and that transaction commits, PostgreSQL **re-checks the `WHERE` against the new row version**. Our compare-and-set relies on exactly this (Part 4).

### Why we stay on Read Committed
Higher levels make the database detect conflicts and abort a transaction, so **every** caller needs retry logic. Instead we use **targeted** tools: row locks, conditional updates and constraints, exactly where needed. That's the common production choice. Interviewers love hearing both options and the trade-off.

### Write skew in our domain (and how we avoid it)
Two organizers publish two *different* shows at the same venue and time:
```
T1: any published show at venue V overlapping 18–21?  → none   → publish show A
T2: any published show at venue V overlapping 19–22?  → none   → publish show B
```
Each transaction checked, each wrote a **different row**, so row locks don't help: they lock different rows. Under Read Committed, **both commit** and the invariant breaks. That's write skew.

**Fix options:**
1. Serializable isolation (the DB detects it; one transaction must retry).
2. Lock something shared (e.g. the venue row) before checking.
3. ✅ **A constraint that spans rows: an exclusion constraint.** The DB itself refuses the second publish, no matter the timing.

The test `test_two_overlapping_shows_published_concurrently_only_one_wins` uses two shows of **two different events** (so no shared lock) and two threads released together: exactly one publishes, and the other gets `venue_double_booked`.

---

## Part 4 — Four concurrency tools (all used in Phase 6)

### 4.1 Atomic conditional UPDATE (compare-and-set): `publish_event`
```python
updated = Event.objects.filter(pk=event_id, status="draft").update(
    status="published", published_at=now, version=F("version") + 1)
```
SQL: `UPDATE events SET ... WHERE id = $1 AND status = 'draft'`

- **One statement** does check and act together, so there's no gap for another request.
- Two concurrent publishers: one gets `rowcount = 1`. The other waits on the row lock, then PostgreSQL re-checks `status = 'draft'` → false → `rowcount = 0`.
- `F("version") + 1` is computed **in the database** (`version = version + 1`), not in Python. Reading it in Python and writing it back would be a lost update.
- Test: `test_concurrent_publish_of_same_event_transitions_exactly_once` uses 8 threads: version ends at exactly 2.

**Best for:** single-row state transitions. Fast, and no long-held lock.

### 4.2 Optimistic locking (version column): `update_event`, `update_show`
```python
Event.objects.filter(pk=event_id, version=expected_version).update(..., version=F("version") + 1)
# rowcount == 0  →  409 version_conflict
```
The client sends the `version` it **read**. If someone saved in between, the version changed and the write is refused.
```
Alice reads v1 ─────────────── saves (v1 → v2) ✔
Bob reads v1 ──────────────────────────────── saves with v1 → 409 (instead of erasing Alice's edit)
```
- **No lock is held** while the human edits a form, which may take minutes. A pessimistic lock held that long would block everyone.
- On the web, the same idea appears as the HTTP `ETag` / `If-Match` headers (412 Precondition Failed).
- Test: `test_patch_with_stale_version_is_rejected_not_overwritten`, plus a threaded version.

**Best for:** user edits with low contention and long "think time".

### 4.3 Pessimistic locking (`SELECT … FOR UPDATE`): `cancel_event`, `create_show`, `publish_show`
```python
with transaction.atomic():
    event = Event.objects.select_for_update().get(pk=event_id)   # others wait here
    ... check several things, write several rows ...
```
**Lock first, then check, then act**, all inside one transaction. Needed when the decision depends on **several rows** (event status + show status + prices).

Variants worth knowing:
| Option | Meaning | Typical use |
|---|---|---|
| `select_for_update()` | Wait for the lock | Default |
| `nowait=True` | Fail immediately if locked | User-facing "someone else is editing" |
| `skip_locked=True` | Skip locked rows | **Job queues / outbox relays** (Phase 7), many workers taking different rows |
| `of=("self",)` | With `select_related`, lock only this table | We use it so `publish_show` doesn't lock the venue row |

**Best for:** multi-row checks and high-contention hot rows. Costs: waiting, and possible deadlocks.

### 4.4 Database constraints as the final arbiter: `publish_show`
UNIQUE, CHECK, FOREIGN KEY and **EXCLUSION**. They are always on, can't be bypassed, and are race-proof. Our exclusion constraint:
```sql
EXCLUDE USING gist (
    venue_id WITH =,                                        -- same venue
    tstzrange(starts_at, ends_at, '[)') WITH &&            -- AND time ranges overlap
) WHERE (status = 'published')                              -- only published shows count
```
- `&&` means "ranges overlap". `'[)'` is a **half-open range**: start included, end excluded. So a show ending at 20:00 and the next starting at 20:00 don't overlap (test: `test_back_to_back_shows_do_not_overlap_half_open_range`).
- It needs a **GiST index**. `venue_id WITH =` inside GiST needs the `btree_gist` extension, which our migration creates.
- The partial `WHERE` means drafts and cancelled shows may overlap freely.
- Violations raise `IntegrityError`. We read the **constraint name** from `exc.__cause__.diag.constraint_name` and map it to `409 venue_double_booked`.

### Choosing a tool

| Situation | Tool |
|---|---|
| Change one row from state X to Y | Conditional UPDATE |
| User edits a form, conflicts are rare | Optimistic version |
| A decision reads several rows, then writes | `SELECT FOR UPDATE` |
| A rule across many rows (uniqueness, no overlap) | DB constraint |
| Workers picking jobs from a table | `FOR UPDATE SKIP LOCKED` |

---

## Part 5 — Deadlocks, lock ordering and phantoms

### Deadlock
```
T1 locks Event E, then wants Show S
T2 locks Show S, then wants Event E      → each waits for the other forever
```
PostgreSQL detects this after `deadlock_timeout` (1 s) and **kills one transaction** with an error.

**Prevention: a global lock order.** In our code, **always lock the event first, then shows**. Every function in `services.py` follows this, which is why `publish_show` first reads the show's `event_id` (no lock), locks the event, and only then locks the show.

### Phantoms: why we lock the *parent*
`cancel_event` runs `UPDATE shows SET status='cancelled' WHERE event_id = E`. A show **inserted concurrently** by `create_show` isn't seen by that UPDATE: it's a *phantom*. You can't lock a row that doesn't exist yet.

**Fix:** both `cancel_event` and `create_show` lock the **event row** first. They serialise: either the show is created before the cancel (and gets cancelled with the rest), or after (and `create_show` sees "cancelled" and refuses).

Test: `test_cancel_event_racing_publish_show_never_leaves_a_published_show` runs the race 5 times. The invariant always holds.

---

## Part 6 — State machines and idempotency

```
         publish             cancel
 draft ───────────► published ───────► cancelled
   │                                       ▲
   └───────────────── cancel ──────────────┘
```
- Only these arrows exist. Anything else → `409 invalid_state_transition`.
- `cancelled` is **terminal**: no edits, no publish.
- **Idempotent operations:** publishing an already-published event returns 200 with the same result, and so does cancelling twice. Networks fail; clients retry. If a retry caused an error or a double effect, clients couldn't safely retry. (Phase 16 generalises this with `Idempotency-Key`.)

---

## Part 7 — Communication between services

| | Synchronous (REST) | Asynchronous (messages / events) |
|---|---|---|
| How | Caller waits for the answer | Producer publishes; consumers process later |
| Coupling | **Temporal**: both must be up at the same time | Producer doesn't care if a consumer is down |
| Consistency | Immediate | **Eventual**: consumers catch up after a delay |
| Failure | Errors propagate up the chain | Messages wait in the queue; retries |
| Use for | Queries needing an answer now; commands needing a result | Notifying others that something *happened* |

**Our rules:**
- **REST** between client and service.
- **No service-to-service REST in the hot path.** Phase 5 removed it for auth (local JWT checks).
- **Events (RabbitMQ)** for "something changed": `event.published`, `show.published`, `show.cancelled`, `user.tokens_revoked`.

### What Phase 7 adds here
Right now `publish_show` changes the database, but **nobody else hears about it**. Booking must build seat inventory and Search must index the show. The naive approach:
```python
show.save()          # 1. commit to DB
rabbit.publish(...)  # 2. crash here → event LOST, Search/Booking never know
```
or the reverse (publish first, then the DB fails → **a phantom event** for something that never happened). This is the **dual-write problem**.

**The transactional outbox (Phase 7):** write the event into an `outbox` table **in the same transaction** as the change. A separate relay publishes it. Atomicity then covers both, and delivery becomes **at-least-once**. That's why consumers must be **idempotent** (dedupe by `event_id`) and tolerate **out-of-order** delivery (compare `version`). Our `version` column is already ready for that.

### Distributed transactions? Why not 2PC
Two-phase commit across Event DB + RabbitMQ + Booking DB would need a coordinator, would block while any participant is down, and RabbitMQ doesn't take part in XA transactions anyway. Microservices prefer **local transactions + events + idempotent consumers**. For multi-step business flows, that's the **Saga** pattern (compensating actions instead of rollback).

### CAP in one paragraph
During a network **P**artition, a distributed system must choose **C**onsistency (refuse some requests) or **A**vailability (answer, possibly with stale data). Our design picks per use-case:
- **Seat allocation (Booking): consistency**, in one PostgreSQL transaction.
- **Search results and token revocation: availability**, eventually consistent.

---

## Part 8 — Other details interviewers check

**Money → `Decimal`, never float.**
`0.1 + 0.2 == 0.30000000000000004` in binary floating point. We use `DecimalField(max_digits=10, decimal_places=2)` and send amounts as strings (`"4999.00"`) in JSON.

**Time → timezone-aware UTC.**
`USE_TZ=True`; clients send ISO 8601 with an offset (`2027-01-18T19:30:00+05:30`); storage is `timestamptz`.

**Status codes we use:**
| Code | When |
|---|---|
| 400 | Malformed input (validation) |
| 401 / 403 | Who are you? / Not allowed |
| 404 | Doesn't exist **or you may not know it exists** (others' drafts) |
| 409 | Conflict with current state (version, state transition, double booking) |
| 422 | Well-formed but breaks a business rule (`prices_incomplete`, `show_in_past`) |

**404 vs 403 for tenancy.** Another organizer asking for my **draft** gets 404: a 403 would confirm it exists. For a **published** event (public anyway), 403 is honest.

**IDOR prevention.** Objects are always loaded via `get_object()` from a `visible_*()` queryset, then `IsOwnerOrAdmin` runs. Changing the ID in the URL doesn't help an attacker.

**Mass assignment.** Create/update serializers simply don't have `organizer_id`, `status` or `version` as writable fields (`version` is the *expected* value, not a new one).

**DRF's `UniqueValidator` is a race.** `ModelSerializer` auto-adds a pre-check query for unique fields (check-then-act). We disabled it on `Category.slug`, so the DB UNIQUE constraint is the single source of truth (409, race-proof). A test caught this.

**Denormalisation needs a guard.** `Venue.capacity` duplicates the sum of rows: fast to read, but it could drift. It's safe here because the layout is immutable and both are written in one transaction.

**`on_delete` choices.** `Show.venue` uses `PROTECT`: you can't delete a venue that has shows. `Event.category` also uses `PROTECT`. Sections and rows use `CASCADE`: they're part of the venue.

---

## Part 9 — Interview questions (with short answers)

1. **What does ACID mean? Give an example of each from a booking system.** See Part 2.
2. **What is PostgreSQL's default isolation level, and what can still go wrong?** Read Committed; non-repeatable reads, phantoms, lost updates, write skew.
3. **Optimistic vs pessimistic locking. When do you use each?** Optimistic: rare conflicts, long think time. Pessimistic: multi-row decisions, hot rows.
4. **How do you prevent a lost update?** Atomic `SET x = x + 1`, a version column, or `SELECT FOR UPDATE`.
5. **What is write skew? Give an example and two fixes.** The overlapping shows: Serializable isolation, a shared lock, or an exclusion constraint.
6. **Why not check "does it exist?" before inserting?** Check-then-act race; use a UNIQUE constraint and catch the error.
7. **What causes deadlocks, and how do you prevent them?** Inconsistent lock order; use a global order, short transactions and timeouts.
8. **What is a phantom, and how do you protect against it?** New rows appearing; lock the parent, use predicate/range constraints, or Serializable.
9. **Why can't some invariants be DB constraints?** Time-dependent (`now()`) or cross-table rules → enforce in the service under locks.
10. **What is idempotency, and why do state transitions need it?** Retries must be safe.
11. **Sync vs async communication: trade-offs?** See Part 7.
12. **What is the dual-write problem? How does the outbox solve it?** See Part 7.
13. **Why not distributed transactions (2PC)?** Blocking, coordinator failure, brokers don't support it → sagas and outbox.
14. **How do you store money and times?** `Decimal`, and UTC `timestamptz`.
15. **409 vs 422?** State conflict vs business-rule violation on valid input.
16. **What is `SKIP LOCKED` for?** Many workers consuming a table queue without blocking each other.

---

## Practical exercise
1. Remove `Event.objects.select_for_update()` from `create_show` and write a test where `cancel_event` and `create_show` race. Can you produce a draft show under a cancelled event?
2. Replace the exclusion constraint with an application check in `publish_show` ("query for an overlapping published show at this venue; if found, raise"), and drop the constraint in a new migration. Run `test_two_overlapping_shows_published_concurrently_only_one_wins` 20 times. How often do **both** publishes succeed, and why (write skew)?
3. Change `F("version") + 1` in `update_event` to a Python-side `event.version + 1` and explain what can go wrong.
