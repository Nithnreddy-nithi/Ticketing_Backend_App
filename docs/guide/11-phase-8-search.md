# 11 · Phase 8: Search with Elasticsearch (walkthrough of what was built)

> **Goal of the phase.** An organizer publishes a show in the Event Service, and a few
> moments later a customer can find it with `GET /api/v1/search?q=coldply`, typo included.
> The Search Service never calls the Event Service. It learns everything from events.

We follow **one show** from "published" to "found by a customer", and stop at each place
where an important idea (the kind interviewers ask about) shows up in the code.

```
Event Service                    RabbitMQ                     Search Service
─────────────                    ────────                     ──────────────
publish_show()                                                 search-indexer process
  └ outbox row ──relay──► event.events ──► search-service.     ├ dedupe row      ┐ one PostgreSQL
                          (topic)          event-events        ├ projection rows │ transaction
                                           (quorum queue)      ├ ES write ───────┼──► Elasticsearch
                                                               └ COMMIT, then ack┘     index shows_v1
                                                                                        alias "shows"
customer ── GET /api/v1/search?q=coldply ──► SearchView ── query DSL ──────────────────────┘
```

Files built in this phase (all in `services/search_service/catalog/`):

| File | Job |
|---|---|
| `models.py` | `EventProjection`, `ShowProjection`: this service's own copy of the catalogue |
| `mapping.py` | How Elasticsearch stores each field (text vs keyword, analysers…) |
| `es.py` | Client, `ensure_index()` (index + alias), "is this error an outage?" |
| `documents.py` | Turn projection rows into one search document (pure function) |
| `projections.py` | The handler logic: lock, version check, update, write ES |
| `handlers.py` | Wrap the logic: ES outage → `TransientError` |
| `query.py`, `serializers.py`, `views.py` | `GET /api/v1/search` |
| `management/commands/search_init.py` | Create the index at container start |

---

## Step 0 · Why a separate search service at all? (CQRS)

PostgreSQL in the Event Service is the **source of truth** (the write model). It's great at
"is this show's price consistent with its venue?" and bad at "find shows matching *coldply*
near Bengaluru, ranked by relevance".

So we keep a second, **read-optimised** copy in another store. This is **CQRS** (Command
Query Responsibility Segregation): writes go to one model and reads to another, shaped for the queries.

The price we pay is **eventual consistency**. A show published at 18:31:25.000 shows up in
search a little later: the relay polls, RabbitMQ delivers, and Elasticsearch refreshes every 1 s.
For browsing a catalogue that's fine. For "is seat A-12 still free?" it is **not**,
which is why seat availability will live in the Booking Service with real transactions (Phase 10+).

> **Interview line:** "Search is a derived, eventually consistent read model. It can always be
> rebuilt from the source of truth, so we never make a decision that needs strong consistency based on it."

---

## Step 1 · The message arrives

The Event Service published a real show (Phase 7 machinery). The relay printed
`{'published': 3, 'failed': 0}`, and the Search queue then held 3 messages:

```
search-service.event-events	3	0        ← event.published + 2 × show.published
booking-service.event-events	2	0        ← Booking only subscribes to show.published
```

**Phase 8 change: one process per queue.** Phase 7 had one consumer per service. Now
`settings.py` has:

```python
TICKETING_EVENTS = {
    "CONSUMERS": {
        "search-service.user-events":  {"user.tokens_revoked": "ticketing_auth.events.handle_tokens_revoked"},
        "search-service.event-events": {"show.published": "catalog.handlers.handle_show_published",
                                        "show.cancelled": "...", "event.published": "...",
                                        "event.updated": "...", "event.cancelled": "..."},
    },
}
```

and Compose runs two containers:

```yaml
search-consumer:  command: [..., "consume_events", "--queue", "search-service.user-events"]
search-indexer:   command: [..., "consume_events", "--queue", "search-service.event-events"]
```

**Why?** If Elasticsearch is down, the indexer waits (Step 6). If revocations were on the same
process, a logged-out user's token would keep working until ES came back. Separating them
is **failure isolation** (the *bulkhead* pattern): one compartment flooding doesn't sink the ship.

---

## Step 2 · The projection: our own copy, in PostgreSQL

Why not write the message straight into Elasticsearch? Two reasons you could see in the code:

1. **One document needs two aggregates.** A show document contains the *event's* title. The
   title can change later (`event.updated`), in a different message, which may be processed
   before or after the show's message.
2. **Versions must be compared safely.** That's a job for row locks, which we already know (Phase 6).

So the Search Service has two tables in **its own** database, `search_db`:

```sql
event_projections(event_id PK, version, title, performer, description, category, status, updated_at)
show_projections (show_id PK, event_id, version, status, data JSONB, updated_at)
                  index (event_id, status)   -- "all published shows of event X"
```

Real rows after the live run:

```
               event_id               | version |             title              | category |  status
 b48d3e16-4621-48ca-9a5b-2cfbdd1e7f9f |       2 | Coldplay: Music of the Spheres | music    | published

show_id  | 61e5a634-…   version | 2   status | published
data     | {"event": {"title": "Coldplay: Music of the Spheres", "version": 2, ...},
            "venue": {"city": "Bengaluru", "name": "Chinnaswamy Stadium", "latitude": "12.978800", ...},
            "prices": [{"amount": "4500.00", "currency": "INR", "category_code": "GOLD"}, ...],
            "starts_at": "2027-01-10T18:31:25.468143+00:00", ...}
```

Notice:
- **No foreign keys to the Event Service.** `event_id` is just a UUID we were told about, the same
  rule as Booking's `user_id`. Each service owns its data.
- `show_projections.data` is **JSONB**: we store the payload as received, minus the seating `layout`
  (Booking needs it; search doesn't). If we later want a new field in the index, the data is already here.
- **A rebuild never needs the Event Service.** Phase 9's reindex reads these rows.

---

## Step 3 · The handler: lock → compare version → update → write ES → commit

`projections.apply_show_published` (simplified):

```python
def apply_show_published(envelope):
    p, version = envelope["payload"], envelope["aggregate_version"]
    event = _locked_event(p["event_id"])                 # 1st lock: event row
    show  = _locked_show(p["show_id"], p["event_id"])    # 2nd lock: show row
    if version <= show.version:
        return "stale"                                   # older or same → ignore
    show.version, show.status = version, "published"
    show.data = {k: v for k, v in p.items() if k != "layout"}
    show.save(update_fields=["version", "status", "data", "updated_at"])
    _index_show(_es(), show, event if event.version else None)   # ES write, lock still held
    return "indexed"
```

and the "make sure the row exists, then lock it" helper:

```python
def _locked_show(show_id, event_id):
    ShowProjection.objects.bulk_create([ShowProjection(show_id=show_id, event_id=event_id)],
                                       ignore_conflicts=True)          # INSERT … ON CONFLICT DO NOTHING
    return ShowProjection.objects.select_for_update().get(pk=show_id) # SELECT … FOR UPDATE
```

**The real SQL** (captured from one `show.published` against `search_db`):

```
BEGIN
SAVEPOINT …                                     ┐ Phase 7 dedupe: has this event_id been processed?
INSERT INTO processed_messages (...)            │
RELEASE SAVEPOINT …                             ┘
INSERT INTO event_projections (..., version=0, ...)  ON CONFLICT DO NOTHING   ← placeholder
SELECT … FROM event_projections WHERE event_id = … FOR UPDATE                  ← lock 1
INSERT INTO show_projections (..., version=0, ...)   ON CONFLICT DO NOTHING
SELECT … FROM show_projections WHERE show_id = … FOR UPDATE                    ← lock 2
UPDATE show_projections SET version=2, status='published', data=…, updated_at=… WHERE show_id=…
      → ES.index(shows, 1c668b01-…, version 2)                                 ← still inside the transaction
COMMIT                                                                         → then ack to RabbitMQ
```

And the same show replayed with an **older version** (a new event_id, so the dedupe doesn't catch it):

```
BEGIN … INSERT processed_messages … SELECT … FOR UPDATE (×2)
COMMIT                         ← no UPDATE, no Elasticsearch call. Log: "stale show.published ignored"
```

### Idea 1 · Why upsert-a-placeholder before locking?
`SELECT … FOR UPDATE` can only lock a row that **exists**. If two messages about a brand-new show
arrive together, both would find nothing to lock and both would insert. The
`INSERT … ON CONFLICT DO NOTHING` guarantees exactly one row exists first, and *then* everyone
queues on the same lock. Version 0 means "nothing applied yet", so any real message (version ≥ 1) wins.

### Idea 2 · Ordering with versions (why not trust arrival order?)
RabbitMQ keeps order **within one queue for one consumer**. But redeliveries, retries, several
consumer processes, and the relay's back-off can all reorder messages. So every message carries
`aggregate_version` (the show's `version` column in the Event Service, bumped on every change),
and we apply **only if newer**. This is the same optimistic-versioning idea as Phase 6, used across services.

> **Interview line:** "Consumers are idempotent (the dedupe table handles exact redeliveries) and
> order-tolerant (version guards handle reordering). Together they make at-least-once delivery safe."

### Idea 3 · Why write Elasticsearch *while holding the lock*?
Imagine two indexer processes, A with show v2 and B with show v3:

```
without the lock held:                       with the lock held (what we do):
A: commit v2 in PG                           A: lock row … write ES v2 … COMMIT
B: commit v3 in PG                           B:   waits on the lock ……………………… lock, sees v2,
B: write ES v3                                    writes ES v3, COMMIT
A: write ES v2   ← ES now has OLD data       ES ends with v3 ✔
```

Holding the lock makes "update the row" and "write the document" happen in the same order for
everyone. The cost is that the row lock is held for one ES round-trip (~milliseconds), only for
that one show.

### Idea 4 · The dual-write problem, and why this is safe
We write two systems (PostgreSQL + Elasticsearch) without a distributed transaction. What can go wrong?

| Failure | What happens | Result |
|---|---|---|
| ES write fails | exception → transaction **rolls back** (row and dedupe row gone) → message retried | ✔ retried |
| ES succeeds, then COMMIT fails | ES has v2, PG still says v0 → message redelivered → handler runs again and writes the **same** v2 doc | ✔ idempotent |
| Process crashes after COMMIT, before ack | redelivery → dedupe row exists → "duplicate", ack | ✔ |

The trick is that the ES write is **idempotent**: indexing the same document under the same ID
twice gives the same result. That's why we use `index` (create-or-replace by ID), never "append".

---

## Step 4 · Building the document (`documents.py`)

One document per **show**, not per event. Users search for "a thing I can attend on a date in a
city", so a document must hold the date, venue and prices. This is **denormalisation**: the event
title is copied into every show document. Search engines have no joins, so you shape documents
around the query.

```python
def show_document(show, event):
    ...
    "min_price": float(min(amounts)),        # precomputed: cheap "price from ₹1500" and sorting
    "max_price": float(max(amounts)),
    "location": {"lat": 12.9788, "lon": 77.5996},  # only if the venue has coordinates
    **event_fields(show.data, event),        # title, performer, description, category, event_version
```

`event_fields` decides **which copy of the event is newer**: the one inside the show message
(`payload.event.version`, added to the Event Service this phase) or the projection row (updated
by `event.updated`). Test `test_show_published_after_newer_event_update_keeps_newer_title` pins
the tricky order:

```
1. event.updated   v4  title "New title"   → projection v4 (no shows yet)
2. show.published  v2  carries event v1 "Old title"
   → document uses projection v4 → title "New title" ✔
```

---

## Step 5 · Elasticsearch: the index, the mapping, the analysers

### What Elasticsearch actually stores: the inverted index
A book's index says "*idempotent* → pages 12, 48". Elasticsearch does the same for every word:

```
"coldplay" → [show 61e5…, show 8ada…]
"stadium"  → [show 61e5…, show 8ada…]
"tour"     → [show 61e5…, show 8ada…]   ← from "touring", after stemming
```

A search looks up words, not rows, so it's fast no matter how many documents there are.
How text is turned into those words is the **analyser**. That's what `mapping.py` configures.

### `text` vs `keyword` (the most common interview question about ES)

| Type | Stored as | Use for | Example |
|---|---|---|---|
| `text` | analysed: split, lower-cased, stemmed | full-text search | title, description |
| `keyword` | one exact token | filters, sorting, aggregations | show_id, category, city |

```python
"title":       {"type": "text", "fields": {"raw": {"type": "keyword"}}},   # both! search on title, sort on title.raw
"description": {"type": "text", "analyzer": "english"},                    # "touring" → "tour"
"category":    {"type": "keyword", "normalizer": "lowercase_ascii"},       # "Music" == "music"
"venue.city":  {"type": "keyword", "normalizer": "lowercase_ascii"},       # "BENGALURU" == "Bengaluru"
"min_price":   {"type": "scaled_float", "scaling_factor": 100},           # stored as integer paise: exact
"location":    {"type": "geo_point"},                                      # Phase 9: "within 10 km"
```

A **normalizer** is the analyser's little sibling for `keyword` fields. It keeps one token but
lower-cases it, so `city=BENGALURU` matches.

### `"dynamic": "strict"`
By default Elasticsearch invents a field type for any unknown field it sees. One buggy message
with `{"price ": …}` (note the space) and you have a new field forever. That's *mapping explosion*.
`strict` makes ES **reject** such a document instead. The integration test asserts the error
`strict_dynamic_mapping_exception`.

### Settings
```python
"number_of_shards": 1,     # a few thousand shows: one shard is fastest
"number_of_replicas": 0,   # single-node dev cluster; production uses ≥ 1 for availability
"refresh_interval": "1s",  # writes become searchable within ~1 s ("near-real-time")
```
**Shards** split an index across nodes (scale), and **replicas** are copies (availability and read
throughput). You can't change the shard count of an existing index, which is one more reason for…

### The alias (`es.py`)
```
alias "shows" ──► index "shows_v1"
```
All code reads and writes **`shows`**. To change the mapping in Phase 9 we build `shows_v2` in the
background, then move the alias in one atomic call, so readers never see a half-built index.
`ensure_index()` creates index + alias together and treats `resource_already_exists_exception`
as success, so two containers starting at once can't fail each other (**idempotent bootstrap**).
`search_init` runs it in the API container's start command, before gunicorn.

---

## Step 6 · When Elasticsearch is down (`TransientError`)

This was the most important design question of the phase. The queue has `x-delivery-limit: 5`
(Phase 7): after 5 failed deliveries a message goes to the **dead-letter queue**. That's right for
a *bug* (a poison message shouldn't block the queue forever). But for an *outage* it would be a disaster:
a 2-minute ES restart would dead-letter every good message.

So failures are now classified (`es.is_transient`):

| Failure | Example | Kind | What the consumer does |
|---|---|---|---|
| Outage | connection refused, timeout, HTTP 429/502/503/504 | **transient** | wait with back-off, retry the **same** delivery in place |
| Bug or bad data | `Decimal("not-a-number")`, mapping rejection | **permanent** | nack → redeliver → after 5, DLQ |

`handlers.py` converts outages:

```python
except Exception as exc:
    if is_transient(exc):
        raise TransientError(...) from exc
    raise
```

and the consumer (in `ticketing_events`) retries without nacking:

```python
except TransientError:
    logger.warning("dependency unavailable; retrying in place", ...)
    self.connection.sleep(delay)          # not time.sleep: keeps RabbitMQ heartbeats alive
    delay = min(delay * 2, max_backoff)   # 1, 2, 4, … 60 s
    close_old_connections()               # don't reuse a possibly-broken DB connection
```

**Live run** (real RabbitMQ + PostgreSQL, nothing on port 9200):

```
dependency unavailable; retrying in place     ← ×6 for the first show.published
search-service.event-events	0	2            ← 2 unacked (1 retrying + 1 prefetched), none ready
search-service.event-events.dlq	0	0            ← nothing dead-lettered
processed | 1        event_proj | 1        show_proj | 0
```

`event.published` succeeded (no shows yet, so no ES call was needed), and the show was safely rolled
back. Then a **stub HTTP server** answering on :9200 stood in for ES coming back (clearly not real
Elasticsearch; the real-ES tests run in CI):

```
CREATE INDEX /shows_v1 aliases {'shows': {'is_write_index': True}} dynamic strict
INDEX /shows/_doc/61e5a634-… version 2 title Coldplay: Music of the Spheres min_price 1500.0 city Bengaluru
INDEX /shows/_doc/8adafa75-… version 2 title Coldplay: Music of the Spheres min_price 1500.0 city Bengaluru

search-service.event-events	0	0      ← drained
search-service.event-events.dlq	0	0
```

6 retries, past the limit of 5, and nothing dead-lettered, because in-place retries are not redeliveries.

**Trade-off (say this in an interview):** while one message waits, the whole queue waits
(*head-of-line blocking*). That's deliberate: order is preserved, and while ES is down every other
message would fail too. The revocation queue is unaffected because it has its own process (Step 1).

---

## Step 7 · Cancellation: tombstones

When `show.cancelled` arrives we **delete** the document. Search contains only bookable shows.
But the projection row is **kept**, with `status='cancelled'` and the new version. That row is a
**tombstone**: proof that "this show reached version 3 and is dead".

Why does it matter? If the cancel (v3) is processed **before** a delayed publish (v2):

```
show.cancelled  v3 → row: v3 cancelled, ES delete (no doc yet; 404 ignored)
show.published  v2 → 2 <= 3 → stale → ignored          ✔ the show is NOT resurrected
```

Without the tombstone, the late publish would find nothing and re-add a cancelled show.
`event.cancelled` cascades to all of its shows. This phase the Event Service started sending each
show's **new version** (`"shows": [{"show_id", "version"}]`), so each cascade is version-checked
too. Older Phase 7 messages with only `show_ids` still work (tolerant reader).

### `event.updated` → many documents
One event title change touches every show of the event. The handler locks the event row, then
`SELECT … FOR UPDATE` the published shows (same lock order: event → show, so no deadlocks with
`show.published`). It re-renders each document and sends them in **one `_bulk` request**. If
any item fails, it raises and the whole message is retried. That's safe because re-rendering is idempotent.

---

## Step 8 · The search API (`GET /api/v1/search`)

```
GET /api/v1/search?q=coldply&city=bengaluru&category=music&limit=20&offset=0
```
**Public** (`AllowAny`, an explicit opt-out of the service's secure default). Browsing needs no account.

`query.py` builds this (exactly what the real client sends, verified by intercepting the request):

```json
{
  "query": {"bool": {
    "must":   [{"multi_match": {"query": "coldply",
                                "fields": ["title^3", "performer^2", "venue.name", "description"],
                                "fuzziness": "AUTO", "operator": "and"}}],
    "filter": [{"range": {"starts_at": {"gte": "now/m"}}},
               {"term": {"venue.city": "bengaluru"}},
               {"term": {"category": "music"}}]}},
  "sort": ["_score", {"starts_at": "asc"}],
  "from": 0, "size": 20, "track_total_hits": true,
  "_source": ["show_id", "event_id", "title", …]
}
```

Line by line:
- **`must` vs `filter`.** `must` clauses are **scored** (how well does it match?). `filter` clauses
  are yes/no, **not scored and cached**. City and date are hard constraints, so they go in `filter`. That's faster and
  doesn't distort relevance.
- **Relevance (BM25).** A match counts more when the word is rare across all documents and
  appears in a short field. `title^3` multiplies title matches by 3: matching the title beats
  matching the description.
- **`fuzziness: AUTO`** allows 1–2 typos depending on word length (edit distance), so `coldply` → `coldplay`.
- **`operator: and`**: "coldplay bengaluru" requires both words, so results narrow as you type more.
- **`now/m`** rounds "now" to the minute, so ES can reuse the cached filter for a minute instead of
  recomputing it on every request.
- **`_source` list**: return only what the UI needs (smaller responses).
- **Without `q`** the query is `match_all` and sorts by date, with `show_id` as a tiebreak so pages are stable.

**Pagination limit.** `offset + limit ≤ 10,000`, or 400. Each shard must collect `offset + limit` hits and the
coordinator sorts them all, so deep pages get expensive. ES refuses beyond 10,000 by default.
Phase 9 adds `search_after` (cursor pagination) for deep scrolling.

**Errors.** Bad params → 400 `validation_error` *before* touching ES. ES unreachable → 503
`search_unavailable` (an outage is not a client error, and the client may retry).

Example response shape:
```json
{"count": 1, "limit": 20, "offset": 0, "took_ms": 3,
 "results": [{"show_id": "s1", "title": "Coldplay", "venue": {"name": "Chinnaswamy", "city": "Bengaluru"},
              "starts_at": "2027-01-20T14:00:00+00:00", "price_from": 1500.0, "currency": "INR",
              "high_demand": true, "score": 4.2}]}
```
*(This one is from the API unit test's stubbed ES. Real ranked results come from the integration tests.)*

---

## Step 9 · A bug this phase found (from Phase 7)

Writing a wiring test showed that **Search and Booking never had `ticketing_events` in
`INSTALLED_APPS`**. Their `processed_messages` table didn't exist, so their consumers would have
crashed on the very first message. Phase 7's tests didn't catch it because they ran the consumer library
against its own test database, not inside these services.

Fix plus guard: `tests/test_event_wiring.py` in Event, Search and Booking checks that
- the app is installed and the `processed_messages` / `outbox_messages` tables exist,
- every configured queue exists in the topology, and every handler path imports.

> **Lesson:** unit tests prove the parts work. *Wiring* tests prove the parts are connected.

---

## Step 10 · Tests: what was run and what wasn't

| Suite | What it proves | Run here? |
|---|---|---|
| `test_documents_and_query.py` | document building, newer-copy rule, query DSL, param limits | ✅ |
| `test_projections.py` (real PostgreSQL, fake ES) | stale ignored, cancel-before-publish, event fan-out, duplicates, outage rolls back, bugs aren't transient | ✅ |
| `test_search_api.py` (stubbed ES) | public endpoint, 400 before ES, 503 on outage, always uses the alias | ✅ |
| `test_event_wiring.py` | app installed, tables, queues, handler imports | ✅ |
| `ticketing_events` `test_consumer.py` (real RabbitMQ) | 8 transient failures → retried in place → success, DLQ empty | ✅ |
| `test_elasticsearch_integration.py` (**real ES**) | strict mapping, typo search, stemming, case-insensitive city, date order, update, cancel, past shows hidden | ❌ **skipped here**: no Elasticsearch download was possible. Runs in CI (`REQUIRE_ELASTICSEARCH=1` makes it fail rather than skip) |

Run the real-ES tests yourself:

```powershell
docker compose up -d postgres elasticsearch
cd services/search_service
$env:DB_HOST="localhost"; $env:ELASTICSEARCH_URL="http://localhost:9200"
pytest -q -m elasticsearch
```

Try it end to end:

```powershell
docker compose up -d --build
# publish an event and a show via the Event Service API (chapter 09), then:
curl "http://localhost:8003/api/v1/search?q=coldply&city=bengaluru"
```

---

## Self-check (interview practice)

1. Why does the Search Service keep PostgreSQL tables at all, if it has Elasticsearch?
2. A `show.cancelled` v3 arrives before `show.published` v2. Walk through both handlers.
3. Why is the Elasticsearch write done *before* COMMIT and while holding the row lock?
4. ES accepted the document, then PostgreSQL's COMMIT failed. What happens next, and why is it OK?
5. Why `keyword` with a normalizer for city, but `text` for title?
6. What's the difference between a clause in `must` and one in `filter`?
7. Why would treating an ES outage like a bug dead-letter good messages? What did we do instead, and what does it cost?
8. Why read and write through an alias instead of the index name?
9. Why is `offset + limit` capped at 10,000?
10. Why do revocations and indexing run in separate processes?

<details><summary>Short answers</summary>

1. Safe version comparison with row locks, merging two aggregates into one document, and rebuilds without replaying events.
2. Cancel creates the row at v3 `cancelled` (a tombstone) and deletes the doc (404 ignored). Publish v2 sees 2 ≤ 3 and is stale, so nothing is written.
3. So concurrent consumers write ES in the same order as they update the row. Otherwise an older doc can overwrite a newer one.
4. The message is redelivered and re-indexes the same document. Indexing by ID is idempotent, so nothing breaks.
5. City is matched exactly (a filter), just case-insensitively. Title needs word-level, typo-tolerant, ranked matching.
6. `must` affects the score. `filter` is yes/no, unscored and cacheable.
7. 5 redeliveries during a short outage → DLQ. We retry in place with back-off (no redelivery count). The cost is head-of-line blocking of that queue.
8. To swap to a rebuilt index atomically (zero downtime, mapping changes).
9. Each shard must gather `offset + limit` hits and the coordinator must sort them all. Use `search_after` for deep paging.
10. Failure isolation: a stuck indexer must never delay security-critical revocations.
</details>
