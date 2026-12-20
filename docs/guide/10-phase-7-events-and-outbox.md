# 10 · Phase 7 — Events Between Services (RabbitMQ + Transactional Outbox)

📁 New library: `libs/ticketing_events/` · Changed: User Service, Event Service, `ticketing_auth`, all service settings, `docker-compose.yml`, CI

We follow **one real message** from start to finish: Alice changes her password in the User Service, and **491 ms later** the Event Service rejects her old token. Before this phase, that took up to 5 minutes. Every output below comes from the real run.

```
User Service (API)          User Service (relay)       RabbitMQ                         Event Service (consumer)
──────────────────          ────────────────────       ────────                         ────────────────────────
BEGIN                                                  exchange: user.events
 UPDATE users (cut-off)                                  │ routing key: user.tokens_revoked
 UPDATE refresh_tokens       SELECT … FOR UPDATE         ├──► event-service.user-events ──► BEGIN
 INSERT outbox_messages       SKIP LOCKED                ├──► search-service.user-events     INSERT processed_messages
COMMIT                       publish → broker confirm    └──► booking-service.user-events    SET revoked_before in Redis
                             UPDATE published_at                                             COMMIT → ack
```

---

## Part 1 · The problem: telling other services

After Phase 6, when Alice publishes a show, only the Event Service's database knows. Search must index it and Booking must create seats. And when Alice changes her password, Event, Search and Booking keep accepting her old token for up to 5 minutes (the gap noted in Phase 5).

### 💡 Synchronous vs asynchronous communication
| | Event calls Booking over REST | Event publishes a message |
|---|---|---|
| Booking is down | Publishing a show **fails** | The message **waits** in Booking's queue |
| Coupling | Both must be up at the same time | Independent |
| Consistency | Immediate | **Eventual**: Booking catches up a moment later |

For "something happened" notifications we use **asynchronous messages** through **RabbitMQ**.

### 💡 The dual-write problem
The obvious code is wrong:
```python
show.save()             # 1. committed to PostgreSQL
rabbit.publish(...)     # 2. crash here → message LOST. Booking never creates the seats.
```
The reverse order is wrong too: publish first, then the commit fails, and everyone hears about a show that doesn't exist. You can't write to two systems atomically. A distributed transaction (2PC) across PostgreSQL and RabbitMQ isn't supported and would be slow and fragile anyway.

### ✅ The fix: transactional outbox
Write the message **into a table in the same database**, in the **same transaction** as the change. A separate process (the *relay*) sends it to RabbitMQ afterwards.
- Transaction commits → the change *and* the message exist → the relay will send it.
- Transaction rolls back → *neither* exists. No ghost events.

---

## Part 2 · The library `ticketing_events`

```
libs/ticketing_events/src/ticketing_events/
├── apps.py        a reusable Django app: each service gets its OWN tables
├── models.py      OutboxMessage, ProcessedMessage
├── migrations/    0001_initial (ships with the library)
├── outbox.py      record_event(), build_envelope()          ← write side
├── topology.py    exchanges, queues, bindings, dead-letter queues
├── rabbit.py      connection + ConfirmingPublisher
├── relay.py       OutboxRelay: outbox → RabbitMQ           ← relay process
├── consumer.py    Consumer: RabbitMQ → handler, dedupe      ← consumer process
└── management/commands/  run_outbox_relay, consume_events, declare_topology, prune_outbox
```
It's a **Django app**: adding `"ticketing_events"` to `INSTALLED_APPS` gives each service its own `outbox_messages` and `processed_messages` tables **in its own database**. Same code, separate data.

---

## Part 3 · Step 1: the User Service records the event

📄 `services/user_service/tokens/revocation.py`
```python
def revoke_all_sessions(user, *, reason):
    now = timezone.now()
    cutoff = now.replace(microsecond=0)
    User.objects.filter(pk=user.pk).update(tokens_valid_after=cutoff)
    RefreshToken.objects.filter(user_id=user.pk, revoked_at__isnull=True).update(revoked_at=now, revoked_reason=reason)
    record_event(
        "user.tokens_revoked",
        aggregate_type="user",
        aggregate_id=user.pk,
        aggregate_version=int(cutoff.timestamp()),
        payload={"user_id": str(user.pk), "revoked_before": int(cutoff.timestamp()), "reason": reason},
    )
```
This runs inside `change_password`'s `transaction.atomic()`, so the password, the cut-off, the refresh revocations and the outbox row **commit together**.

📄 `libs/ticketing_events/src/ticketing_events/outbox.py`
```python
def record_event(event_type, *, aggregate_type, aggregate_id, aggregate_version, payload, exchange=None):
    if not transaction.get_connection().in_atomic_block:
        raise OutboxMisuse("record_event() must be called inside transaction.atomic()")
    ...
    return OutboxMessage.objects.create(event_id=..., event_type=..., exchange=..., envelope=build_envelope(...))
```
**Why refuse to run outside a transaction?** In autocommit mode the INSERT would commit **on its own**, separately from the business change: exactly the dual write we're avoiding. Failing loudly beats being silently unsafe. (Test: `test_record_event_refuses_to_run_outside_a_transaction`.)

### The envelope (same shape for every message)
```json
{"event_id": "8e28347e-0447-…",          ← unique: consumers dedupe on it
 "event_type": "show.published",          ← also the RabbitMQ routing key
 "aggregate_type": "show", "aggregate_id": "1d747eb4-…",
 "aggregate_version": 2,                  ← consumers ignore anything older than what they have
 "occurred_at": "2026-12-20T17:43:09.899165+00:00",
 "producer": "event-service", "schema_version": 1,
 "correlation_id": "e4927b27d834…",       ← the X-Request-ID of the HTTP call that caused it
 "payload": { … }}
```

### 💡 aggregate_version for a user?
The users table has no `version` column. The revocation cut-off **only ever grows**, so its Unix time is a natural, always-increasing version: `aggregate_version = int(cutoff.timestamp())`.

### Real SQL inside the business transaction
```sql
BEGIN;
  ... (password + cut-off + refresh-token UPDATEs)
  INSERT INTO outbox_messages (event_id, event_type, exchange, aggregate_type, aggregate_id,
                               aggregate_version, envelope, created_at, published_at, attempts, available_at, last_error)
  VALUES ('b9053c25…', 'user.tokens_revoked', 'user.events', 'user', '105e06a1…', 1797788520, '{…}', now, NULL, 0, now, '');
COMMIT;
```

### What the Event Service records (📄 `events/services.py` + `events/messages.py`)
| Use-case | Event | Payload highlights |
|---|---|---|
| `publish_event` | `event.published` | title, performer, category, status (only when the state actually changed) |
| `update_event` | `event.updated` | new fields + new version |
| `cancel_event` | `event.cancelled` | `show_ids`: **one** message for the whole cascade |
| `publish_show` | `show.published` | venue, times, prices (as strings), **compact layout** |
| `cancel_show` | `show.cancelled` | show_id, event_id |

`update_event` and `publish_event` weren't in a transaction before. Now they are, so the UPDATE and its outbox row commit together.

**Atomicity proven:** in `test_failed_publish_leaves_no_message_atomicity`, a show that fails the overlap check (409) leaves **no** `show.published` row: the whole transaction rolled back, outbox row included.

### 💡 Event-carried state transfer
`show.published` carries everything Booking needs (layout, prices, times), so **Booking never calls the Event Service back**. The layout is the compact form (a few KB), not 50,000 seats.

---

## Part 4 · Step 2: the relay publishes it

📄 `relay.py` → `OutboxRelay.run_once()`, run forever by `python manage.py run_outbox_relay`

**Real SQL of one cycle:**
```sql
BEGIN;
SELECT ... FROM outbox_messages
 WHERE (available_at <= now AND published_at IS NULL)
 ORDER BY id ASC LIMIT 100
 FOR UPDATE SKIP LOCKED;                       -- lock these rows; skip rows another relay holds
-- for each row: publish to RabbitMQ and WAIT for the broker's confirm
UPDATE outbox_messages SET published_at = now WHERE id = 5;
COMMIT;
```

### 💡 `FOR UPDATE SKIP LOCKED`: many workers, no duplicates
With two relays, plain `FOR UPDATE` would make the second **wait** for the first. Plain `SELECT` would make both **send the same rows**. `SKIP LOCKED` makes each relay take **different** rows: parallel work without double-sending.
- Test `test_two_relays_never_publish_the_same_row_skip_locked`: 2 relay threads, 40 messages, each delivered exactly once.
- **It happened for real, too:** a mistake in my start script left **two relays and two consumers** running during the live demo, and every message was still processed exactly once.

### 💡 Publisher confirms
📄 `rabbit.py`
```python
self.channel.confirm_delivery()                              # turn on confirms for this channel
self.channel.basic_publish(exchange, routing_key, body, properties=props, mandatory=True)
```
- **Confirms:** `basic_publish` returns only after RabbitMQ has **taken responsibility** for the message. Without them, a broker crash just after receiving the bytes loses the message, and we'd still mark it published.
- **`delivery_mode=2` (persistent):** the message survives a broker restart.
- **`mandatory=True`:** if **no queue** is bound for that routing key, RabbitMQ hands the message back (`UnroutableError`) instead of silently dropping it. Test: `test_unroutable_message_is_detected_not_silently_dropped`.

### 💡 At-least-once, not exactly-once
| Crash moment | Result |
|---|---|
| Before publishing | Row still pending → sent next cycle |
| After the confirm, before COMMIT | `published_at` not saved → **sent again** (duplicate) |
| Broker down | `PublishError` → back-off → retried later; nothing lost |

So **duplicates are possible by design**, and consumers must handle them (Step 4).

### 💡 Back-off when the broker is down
```python
def backoff_seconds(attempts): return min(2 ** attempts, 300)    # 2, 4, 8, … max 5 min
```
The relay records `attempts`, `available_at` (retry no earlier than…) and `last_error`. It **never gives up**: an outbox row is a promise.

**Real outage run:** RabbitMQ stopped → `POST /events` **201**, `POST /events/{id}/publish` **200** (the API kept working), `/health/ready` = `degraded`. The outbox row showed `attempts = 1`, `last_error = "connection problem: StreamLostError"`. RabbitMQ started → the same row became `published = true`. **Nothing lost.**

---

## Part 5 · Step 3: RabbitMQ routes it

📄 `topology.py`
```python
EXCHANGES = ["user.events", "event.events", "booking.events"]       # one per producing service
QUEUES = {
    "event-service.user-events":   [("user.events", "user.tokens_revoked")],
    "search-service.user-events":  [("user.events", "user.tokens_revoked")],
    "booking-service.user-events": [("user.events", "user.tokens_revoked"), ("user.events", "user.deactivated")],
    "search-service.event-events": [("event.events", "event.*"), ("event.events", "show.*")],
    "booking-service.event-events": [("event.events", "show.published"), ("event.events", "show.cancelled"),
                                     ("event.events", "event.cancelled")],
}
```

### 💡 Exchange → binding → queue
- A **producer** publishes to an **exchange**, never directly to a queue.
- A **topic exchange** routes by **routing key** pattern: `show.*` matches `show.published` and `show.cancelled`; `#` matches anything.
- Each consumer has **its own queue**, so one message is copied to every interested service (fan-out). Search and Booking get the same `show.published` independently.

**Real routing (from `rabbitmqctl` after publishing a show and cancelling its event):**
```
search-service.event-events    3 messages   (event.published, show.published, event.cancelled)
booking-service.event-events   2 messages   (show.published, event.cancelled)
```
Exactly what the bindings say.

### 💡 Why declare queues that nobody consumes yet?
A message sent to an exchange with **no bound queue is dropped**. Search and Booking consumers only arrive in Phases 8 and 10, so their queues exist **now**, and events wait there safely. Declarations are idempotent, so every relay and consumer declares the whole topology at start-up.
*Trade-off:* one shared file knows every queue (some coupling) vs. losing early messages.

### 💡 Quorum queues, delivery limit, dead-letter queue
```python
{"x-queue-type": "quorum", "x-delivery-limit": 5, "x-dead-letter-exchange": "dlx"}
```
- **Quorum queue:** replicated and durable (the modern default), and it **counts redeliveries**.
- **Delivery limit 5:** after 5 failed redeliveries, the broker moves the message to **`<queue>.dlq`** (dead-letter queue) instead of retrying forever and blocking the queue (a "poison message").
- A human inspects the DLQ, fixes the bug, and replays the messages.

**Gotcha found during the demo:** "peeking" at a message by reading it and putting it back (`nack` + requeue) **counts as a failed delivery**. Three peeks pushed a healthy message to delivery count 3. Peek carefully, or use a test queue.

---

## Part 6 · Step 4: the Event Service consumes it

📄 `consumer.py`
```python
def process(envelope, *, queue, handlers) -> str:
    handler = handlers.get(envelope["event_type"])
    if handler is None:
        return "ignored"                                    # tolerant reader
    with transaction.atomic():
        try:
            with transaction.atomic():                      # savepoint around ONLY the dedupe insert
                ProcessedMessage.objects.create(event_id=envelope["event_id"], queue=queue,
                                                event_type=envelope["event_type"])
        except IntegrityError:
            return "duplicate"
        handler(envelope)                                   # the service's reaction
    return "handled"
```
And in `_on_message`, it **acks only after** `process()` returns, meaning after COMMIT.

### 💡 Idempotent consumer = at-least-once + dedupe
**Real SQL, first delivery:**
```sql
BEGIN;
SAVEPOINT s1;
INSERT INTO processed_messages (event_id, queue, event_type, processed_at) VALUES ('747e75ac…', 'event-service.user-events', 'user.tokens_revoked', now);
RELEASE SAVEPOINT s1;
-- handler: record_revocation() in Redis
COMMIT;      → then basic_ack
```
**Real SQL, the same message delivered again:**
```sql
BEGIN;
SAVEPOINT s2;
INSERT INTO processed_messages ... ('747e75ac…', ...);   -- duplicate primary key!
ROLLBACK TO SAVEPOINT s2;                                 -- → "duplicate", handler NOT called
RELEASE SAVEPOINT s2;
COMMIT;      → ack (it was already done)
```

### 💡 Why ack *after* commit?
| Order | Crash in between | Result |
|---|---|---|
| ack, then commit | After the ack | Broker forgot it, DB never saved it → **lost** ❌ |
| commit, then ack ✅ | After the commit | Broker redelivers → dedupe row → harmless duplicate |

### What each outcome does
| Situation | Action |
|---|---|
| Handled / duplicate / unknown type | `basic_ack` |
| Handler raised an error | `basic_nack(requeue=True)`: retried; after 5 tries → DLQ |
| Not valid JSON / no event_id | `basic_reject(requeue=False)`: straight to the DLQ (retrying can't fix it) |

Tests (real RabbitMQ): `test_end_to_end_consumer_handles_acks_and_dedupes` (sent twice, handled once), `test_poison_message_goes_straight_to_the_dead_letter_queue`, `test_always_failing_handler_is_dead_lettered_after_the_delivery_limit` (exactly 1 + 5 attempts, then DLQ).

**A failed handler leaves no trace.** The dedupe row is rolled back together with the handler's work, so the retry really runs again (`test_failed_handler_leaves_no_trace_so_the_retry_runs_it_again`).

### 💡 prefetch
`basic_qos(prefetch_count=10)`: at most 10 unacknowledged messages are in flight to this consumer. The rest stay in the queue for other consumers, which gives fair load balancing when you run several.

### Reconnecting (a bug found live)
During the outage test the **consumer crashed** when RabbitMQ stopped (`ConnectionClosedByBroker`). Fixed with `Consumer.run_forever()`: catch connection errors, wait 1, 2, 4… up to 30 s, reconnect. Re-tested live: the broker was stopped and started, the consumer logged `broker connection lost; reconnecting` 3 times, then `consumer started`, and the revocation demo worked again (**487 ms**).

---

## Part 7 · Step 5: the handler closes the Phase 5 gap

📄 `libs/ticketing_auth/src/ticketing_auth/events.py`
```python
def handle_tokens_revoked(envelope):
    payload = envelope["payload"]
    record_revocation(payload["user_id"], int(payload["revoked_before"]))
```
📄 `ticketing_auth/revocation.py`: "keep the larger cut-off", now **atomic** with a Redis Lua script:
```lua
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
local new = tonumber(ARGV[1])
if new > current then redis.call('SET', KEYS[1], new, 'EX', ARGV[2]) return new end
redis.call('EXPIRE', KEYS[1], ARGV[2]) return current
```
A Lua script runs **atomically inside Redis**: no other command can interleave between the GET and the SET. That fixes the get-then-set race noted in Phase 5. Out-of-order or duplicate events can't lower a cut-off (test: `test_record_revocation_is_atomic_max_on_real_redis`).

### 💡 Side effects outside the database
The Redis write isn't covered by the PostgreSQL transaction. That's acceptable because it's **idempotent**: if Redis succeeds and the commit fails, the message is redelivered and writes the same value again. When a handler touches something outside the DB, make that action idempotent.

**Real result:**
```
1. Event Service whoami with Alice's token: 200
2. Password changed in User Service: 204
3. Event Service now rejects the old token after 491 ms: token_revoked
```

---

## Part 8 · Running it (Docker Compose)

New containers reuse their service's image with a different command:
| Container | Command | Job |
|---|---|---|
| `user-outbox-relay` | `run_outbox_relay` | User outbox → `user.events` |
| `event-outbox-relay` | `run_outbox_relay` | Event outbox → `event.events` |
| `event-consumer` | `consume_events` | Revocations for the Event Service |
| `search-consumer` | `consume_events` | Revocations for Search (catalogue events: Phase 8) |
| `booking-consumer` | `consume_events` | Revocations for Booking (show events: Phase 10) |

- Workers wait for their API container to be **healthy**, because the API runs the migrations. A consumer must never process a message before its tables exist.
- `init: true` passes `docker stop`'s SIGTERM through, so workers finish the current batch or message and exit cleanly.
- pika's very chatty INFO logs are silenced (`"loggers": {"pika": {"level": "WARNING"}}`).

```powershell
docker compose up -d --build
docker compose ps                                     # 5 new worker containers, "running"
docker compose logs -f event-consumer                 # watch "message processed"
# RabbitMQ UI: http://localhost:15672  (ticketing / ticketing_pw) → Queues
docker compose exec event-service python manage.py declare_topology     # (re)create queues by hand if needed
docker compose exec user-service python manage.py prune_outbox --days 7 # delete old published rows
```

---

## Part 9 · Tests (221 total, all passing)
| Suite | New in Phase 7 |
|---|---|
| `ticketing_events` (real PostgreSQL + RabbitMQ) | 19: outbox atomicity, envelope, confirms, broker-down retry, unroutable detection, **SKIP LOCKED with 2 relays**, dedupe, tolerant reader, failed-handler rollback, poison → DLQ, **delivery limit → DLQ** |
| User Service | 5: password change / deactivation / role change / logout-all publish the right events; failures and plain logout publish nothing |
| Event Service | 7: every state change announced once; stale or failed changes announce nothing; payload contents; **consuming a revocation makes the old token fail** |
| `ticketing_auth` | 2: the handler, and the atomic Lua max on real Redis |

---

## Part 10 · Interview corner
1. **What is the dual-write problem? Give two failure orders.** Part 1.
2. **How does the transactional outbox solve it? What does it guarantee?** At-least-once delivery, no ghost events.
3. **Why can't the outbox give exactly-once delivery?** Crash between confirm and commit → resend. Exactly-once *processing* = at-least-once + idempotent consumer.
4. **What does `FOR UPDATE SKIP LOCKED` do, and why is it ideal for queues in a table?** Part 4.
5. **What are publisher confirms? What happens without them?** Part 4.
6. **Exchange vs queue vs binding? Topic vs direct vs fanout?** Part 5.
7. **How do you handle poison messages?** Delivery limit + DLQ; reject unparseable messages immediately.
8. **Why ack after commit and not before?** Part 6 table.
9. **How do you make consumers idempotent?** A dedupe table in the same transaction; idempotent side effects.
10. **How do consumers deal with out-of-order messages?** `aggregate_version` ("ignore older than what I have"); for revocations, "keep the max".
11. **Why not call Booking over REST when a show is published?** Temporal coupling vs eventual consistency.
12. **What's a tolerant reader, and why does it matter for schema evolution?** Ignore unknown types and fields; add fields freely; bump `schema_version` for breaking changes.
13. **Why might peeking at a quorum queue message be dangerous?** Requeues count toward the delivery limit.

## Try it yourself
1. In `consumer.py`, move `basic_ack` **before** `process()`. Write a test where the handler raises: is the message lost?
2. Remove `SKIP LOCKED` from the relay (keep `FOR UPDATE`) and run the two-relay test. What changes in timing and parallelism?
3. Stop RabbitMQ (`docker compose stop rabbitmq`), change a password, look at `outbox_messages` (`attempts`, `last_error`), then start it and watch the row get published.
