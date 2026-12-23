# Domain Events (planned)

Status: **implemented in Phase 7** for producers (User, Event) and for `user.tokens_revoked` consumers (Event, Search, Booking). Search consumes catalogue events in Phase 8, Booking in Phase 10. Their queues already exist and hold events until then.

## Envelope

Every message has the same envelope. Consumers depend only on the envelope plus the payload fields they actually use (a *tolerant reader*).

```json
{
  "event_id": "7d3c…",             // UUID, unique per event — dedupe key
  "event_type": "show.published",  // also the routing key
  "aggregate_type": "show",
  "aggregate_id": "a1b2…",
  "aggregate_version": 4,          // monotonically increasing per aggregate — ordering guard
  "occurred_at": "2026-12-17T16:58:00Z",
  "producer": "event-service",
  "schema_version": 1,
  "correlation_id": "req-…",       // X-Request-ID that caused it
  "payload": { … }
}
```

## Topology

```
exchange user.events   (topic, durable)  ──► queue booking.user-events   ──► DLQ booking.user-events.dlq
                                         ──► queue event.user-events     ──► DLQ …
                                         ──► queue search.user-events    ──► DLQ …
exchange event.events  (topic, durable)  ──► queue search.event-events  (binding: event.*, show.*)
                                         ──► queue booking.event-events (binding: show.published, show.cancelled, event.cancelled)
exchange booking.events (topic, durable) ──► (no consumer yet; Search may use booking.availability_changed for "sold out")
```

## Catalogue

| Event | Producer | Consumers | Payload (key fields) |
|---|---|---|---|
| `user.tokens_revoked` | User | Event, Search, Booking | `user_id`, `revoked_before`, `reason` |
| `user.deactivated` | User | Booking | `user_id` (Booking releases that user's active holds) |
| `event.published` | Event | Search | full searchable event doc fields |
| `event.updated` | Event | Search | changed descriptive fields + version |
| `event.cancelled` | Event | Search, Booking | `event_id`, `show_ids[]`, `shows[{show_id, version}]` (Phase 8) |
| `show.published` | Event | Search, Booking | `show_id`, `event_id`, `organizer_id`, times, venue/city/geo, `high_demand`, `prices{category:amount}`, compact `layout`, `event{title, performer, description, category, version}` (Phase 8) |
| `show.updated` | Event | Search | time/status changes + version |
| `show.cancelled` | Event | Search, Booking | `show_id`, `reason` |
| `booking.confirmed` | Booking | (future) | `booking_id`, `user_id`, `show_id`, seat count, total |
| `booking.cancelled` | Booking | (future) | `booking_id`, `show_id` |
| `booking.availability_changed` | Booking | Search (optional) | `show_id`, `bucket: available|low|sold_out` |

Compact layout example (≈1 KB for a 50,000-seat arena):

```json
"layout": [
  { "section": "A", "category": "PLATINUM",
    "rows": [ { "row": "1", "from": 1, "to": 40 }, { "row": "2", "from": 1, "to": 42 } ] }
]
```

## Consumer rules
1. **Dedupe**: insert `event_id` into `processed_event` in the same DB transaction as the side effect. A unique violation means the event was already handled, so ack and skip.
2. **Ordering**: apply only if `aggregate_version > stored_version`. Otherwise ack and skip (stale).
3. **Poison messages**: quorum queues with `x-delivery-limit: 5`. After 5 failed redeliveries RabbitMQ dead-letters the message to `<queue>.dlq`. Unparseable messages are rejected straight to the DLQ. Alert on DLQ depth.
4. **Ack after commit**, never before.

## Implementation notes (Phase 7)
- Producer: `record_event()` inside the business transaction → `outbox_messages`. The relay (`manage.py run_outbox_relay`) publishes with confirms, `delivery_mode=2` and `mandatory=True`.
- Consumer: `manage.py consume_events`. Dedupe row in `processed_messages` in the same transaction as the handler; ack after commit; prefetch 10.
- Topology: `libs/ticketing_events/src/ticketing_events/topology.py`, declared idempotently by every relay and consumer.
- `user.*` events use the revocation cut-off's Unix time as `aggregate_version` (the users table has no version column; the cut-off only grows).

## Implementation notes (Phase 8)
- **Search consumers.** `search-service.event-events` (the indexer) and `search-service.user-events` (revocations) run as two processes, configured by `TICKETING_EVENTS["CONSUMERS"]`.
- **Payload additions** (tolerant-reader safe):
  - `show.published.event.version` and `.description`.
  - `event.cancelled.shows[]` carries each show's new version, so a late `show.published` can't resurrect a cancelled show.
- **Transient vs. permanent failures.** A handler raises `TransientError` for outages (Elasticsearch down, 429/502/503/504). The consumer retries it in place with back-off (1 s doubling to 60 s) without nacking, so the delivery limit isn't used up. Any other exception is a nack + requeue and counts toward the DLQ limit.
