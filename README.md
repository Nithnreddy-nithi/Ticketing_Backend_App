# Ticket Booking System — Microservices Learning Project

A production-oriented ticket booking backend (in the style of BookMyShow or Ticketmaster), built one phase at a time to learn microservices, distributed systems and system design.

> **Current status: Phases 1–8 complete.** The monorepo, Docker Compose stack and four services with health checks are in place. The **User Service is fully implemented**: registration, Argon2id, roles, admin, RS256 JWT, JWKS, key rotation, refresh rotation with reuse detection, and revocation. Event, Search and Booking **verify tokens locally** with the shared `ticketing_auth` library (cached JWKS, no per-request call to the User Service). The **Event Service** manages categories, venues with seating layouts, events, shows and prices (Phase 6). Services exchange **domain events through RabbitMQ using a transactional outbox** (Phase 7). The **Search Service** builds a projection from catalogue events and indexes published shows into **Elasticsearch** behind an alias, with a public `GET /api/v1/search` (Phase 8). Booking has no domain code yet. Tests: 259 passing + 3 Elasticsearch integration tests that run in CI (66 User, 67 Event, 44 Search, 16 Booking, 45 `ticketing_auth`, 21 `ticketing_events`). **Not run in the authoring environment:** the Elasticsearch integration tests (no Elasticsearch download was possible there; CI runs them against `elasticsearch:8.15.3`) and the Docker images. The compose file passes `docker compose config`.

## Quick start (Windows PowerShell)

```powershell
Copy-Item .env.example .env                      # optional; compose has dev defaults
docker compose up -d --build                     # core stack (add --profile observability for Kibana)
docker compose ps                                # all services should become "healthy"
Invoke-RestMethod http://localhost:8001/health/ready
# Create the first admin (the only way to get the admin role):
docker compose exec -e DJANGO_SUPERUSER_PASSWORD='Admin-Pass-2026!' user-service python manage.py createsuperuser --noinput --email admin@ticketing.local
# Run a service's tests inside its container:
docker compose exec user-service pytest -q
```

Deep dive: [User Service guide](docs/services/user-service.md).

📘 **Learning guide**: every concept in the code explained, chapter by chapter (Phase 5 → 07, Phase 6 → 08–09, Phase 7 events/outbox → 10, Phase 8 search → 11): [docs/guide/](docs/guide/00-how-to-read-this-guide.md).

## Services

| Service | Port (dev) | Responsibility | Storage |
|---|---|---|---|
| User Service | 8001 | Registration, login, Argon2id hashing, RS256 JWT access tokens, rotating refresh tokens, revocation, JWKS, roles, account admin | PostgreSQL `users_db` |
| Event Service | 8002 | Venues and layouts, categories, events, shows, pricing, publish/cancel, domain events | PostgreSQL `events_db` |
| Search Service | 8003 | Elasticsearch indexing, full text, autocomplete, filters, idempotent and order-tolerant sync, reindex/reconcile | Elasticsearch, PostgreSQL `search_db` |
| Booking Service | 8004 | Seat inventory, availability, holds and expiry, confirm/cancel, no double booking, idempotency, waiting room, reconciliation | PostgreSQL `booking_db` (authoritative), Redis |

Infrastructure: PostgreSQL 16, Redis 7, RabbitMQ 3.13 (management UI :15672), Elasticsearch 8 (:9200), Kibana (:5601), Celery + Celery Beat.
Not built (by design): separate auth/payment/notification services, frontend, API gateway, Kafka, Kubernetes.

## Architecture at a glance

```mermaid
flowchart LR
    C[Client] --> US[User :8001]
    C --> ES[Event :8002]
    C --> SS[Search :8003]
    C --> BS[Booking :8004]
    ES -. cached JWKS .-> US
    BS -. cached JWKS .-> US
    SS -. cached JWKS .-> US
    US -->|user.*| MQ[(RabbitMQ)]
    ES -->|event.* show.*| MQ
    MQ --> SS
    MQ --> BS
    BS --> PG[(booking_db — authority)]
    BS --> R[(Redis — assist)]
    SS --> EL[(Elasticsearch)]
```

Key ideas:
1. **Centralised identity, decentralised verification.** Only the User Service signs tokens, with RS256. The other services verify locally with cached JWKS and make no per-request call to the User Service.
2. **Each service owns its data.** There are separate databases and separate DB roles, and no cross-service foreign keys or queries. `organizer_id` and `user_id` are plain UUID references.
3. **Events, not shared tables.** A transactional outbox goes to RabbitMQ, and consumers are idempotent and tolerate reordering.
4. **PostgreSQL decides who gets a seat.** Redis queues users and caches data. It never decides correctness.
5. **Queue first, then bounded writes.** A waiting room admits users at a rate the database can sustain.

Full detail is in the docs:
- [Requirements, roles, auth matrix, capacity estimate](docs/requirements.md)
- [Architecture & sequence diagrams](docs/architecture.md)
- [Architecture decision records](docs/decisions.md)
- [API contracts (planned)](docs/api.md)
- [Domain events (planned)](docs/events.md)

## Roles

| Role | Can do |
|---|---|
| customer | Search, view, join the waiting room, hold/confirm/cancel own bookings |
| organizer | Everything public, plus create and manage **own** venues/events/shows |
| admin | Manage all platform resources and users, reindex, reconcile |

## Repository layout

```
ticket-booking/
├── README.md
├── docs/                      # Phase 1 (done)
├── libs/ticketing_common/     # env, request IDs, error shape, health (Phase 2) ✅
├── libs/ticketing_auth/       # decentralised JWT verification (Phase 5) ✅
├── libs/ticketing_events/     # outbox, relay, idempotent consumers, topology (Phase 7) ✅
├── services/
│   ├── user_service/          # Phases 3–4 ✅
│   ├── event_service/         # Phase 6 ✅
│   ├── search_service/        # Phases 8–9
│   └── booking_service/       # Phases 10–18
├── infra/postgres/init/       # 4 DBs + 4 roles (Phase 2) ✅
├── loadtests/                 # Locust (Phase 21)
├── docker-compose.yml         # Phase 2 ✅
└── .github/workflows/ci.yml   # test matrix per service + compose check (Phase 2) ✅
```

## Phase plan

The original 20-phase plan is expanded to 23 phases because of the User Service.

| # | Phase | Status |
|---|---|---|
| 1 | Requirements and architecture (4 services) | ✅ Done (docs only) |
| 2 | Project structure, Docker Compose, health checks, CI skeleton | ✅ Done |
| 3 | User Service: custom user model, registration, Argon2id, roles, account/admin APIs | ✅ Done |
| 4 | User Service: RS256 JWT, JWKS, key rotation, refresh rotation + reuse detection, logout | ✅ Done |
| 5 | Shared `ticketing_auth` library: decentralised verification, permissions | ✅ Done |
| 6 | Event Service models and APIs (with organizer ownership) | ✅ Done |
| 7 | RabbitMQ and transactional outbox (incl. `user.tokens_revoked` propagation) | ✅ Done |
| 8 | Search Service and Elasticsearch indexing | ✅ Done |
| 9 | Advanced search and index synchronisation (dedupe, ordering, reindex) | Planned |
| 10 | Booking Service database design and inventory | Planned |
| 11 | Seat availability | Planned |
| 12 | PostgreSQL concurrency control | Planned |
| 13 | Temporary seat holds and expiration | Planned |
| 14 | Redis distributed locking (experiments) | Planned |
| 15 | Booking confirmation and cancellation | Planned |
| 16 | Idempotency | Planned |
| 17 | Background processing and recovery | Planned |
| 18 | Virtual waiting room and admission control | Planned |
| 19 | Caching and database optimisation | Planned |
| 20 | Failure handling and reconciliation | Planned |
| 21 | Integration, concurrency and load testing | Planned |
| 22 | Logging and observability | Planned |
| 23 | Final architecture review | Planned |

## Completed phases log

### Phase 1 — Requirements and architecture
- Defined the scope of the four services, the roles and the authorization matrix.
- Capacity estimate for 50 k seats and 1 M users. This sizes the waiting room at ~100 admissions/s, ~150 write tx/s and a ~5 min sell-out.
- 14 ADRs, including RS256 + JWKS, opaque rotating refresh tokens with reuse detection, event-propagated revocation cut-off, outbox, and PostgreSQL as the seat authority.
- Planned API contracts and the domain-event catalogue.
- Tests: none. This phase has no executable code.

### Phase 2 — Project structure and Docker Compose
- Compose stack: PostgreSQL 16 (4 DBs, 4 roles, cross-DB CONNECT revoked, verified), Redis 7.4, RabbitMQ 3.13 + UI, Elasticsearch 8.15, Kibana (profile `observability`).
- `libs/ticketing_common`: env helpers, `X-Request-ID` middleware (validated), one error shape, `/health/live` and `/health/ready` with critical/optional dependency levels.
- Four Django service skeletons with their own Dockerfiles, settings and test settings. Production refuses to start with dev secrets.
- CI: matrix job per service on a PostgreSQL service container, a migration-drift check, and `docker compose config`.
- Tests: 16 (health and request-ID behaviour across the Event/Search/Booking skeletons).

### Phase 3 — User Service: accounts
- UUID `User` with normalised email (DB CHECK constraint), single `role`, `is_active`, `tokens_valid_after`.
- Argon2id hashing with transparent PBKDF2 → Argon2 upgrade. Password validators, 128-char cap.
- Register (race-safe via UNIQUE), profile, password change (revokes everything), admin list/filter, activate/deactivate, role change (revokes tokens; admins cannot modify themselves).
- Fail-open rate limiting for register/login/refresh.

### Phase 4 — User Service: tokens
- RS256 access tokens (5 min) with `kid`. JWKS at `/.well-known/jwks.json` with Cache-Control.
- Signing keys encrypted at rest (Fernet). NEXT → ACTIVE → RETIRED lifecycle with safety checks. Partial unique index guarantees a single active key. Admin API and management commands.
- Opaque refresh tokens (hashed), rotation under `SELECT … FOR UPDATE`, reuse detection that revokes the family, 10 s grace replay for concurrent tabs, logout, logout-all.
- Tests: 61 for the User Service, including real-thread races on PostgreSQL, `alg:none`, RS→HS confusion, tampering, key rotation, and the planted "raise inside atomic" regression.
- **Not yet:** publishing `user.tokens_revoked` (Phase 7). Other services cannot verify tokens yet (Phase 5).

### Phase 5 — Decentralised authentication
- `libs/ticketing_auth`: a JWKS client with three cache layers (process memory → Redis → HTTP), unknown-kid refetch with rate limiting, stale-while-unavailable (6 h) with failure back-off, single-flight locking, and defensive parsing.
- Verifier (alg allow-list before key lookup, kid, signature, iss/aud/exp, claim shapes), revocation cut-offs in Redis (fail open), `TokenUser` principal, role and ownership permissions, `/auth/whoami`, and test helpers.
- Event, Search and Booking: JWT authentication and **IsAuthenticated by default**, a Redis cache, `TICKETING_AUTH` settings.
- 401 for bad tokens vs **503 `auth_unavailable`** when keys can't be obtained.
- Live check: 41 authenticated calls caused 2 JWKS fetches. With the User Service stopped, services kept authenticating, including a restarted one (keys from Redis).
- Fixed a flaky Phase 4 test (it read the clock twice).
- **Not yet:** revocation events reaching other services (Phase 7). Until then, Event/Search/Booking accept a revoked user's token for ≤ 5 min.

### Phase 6 — Event Service
- Models: Category, Venue (+ sections, rows, computed capacity, immutable layout), Event, Show, ShowPrice. Organizer is an external UUID with no FK.
- 16 business invariants, each enforced at the lowest possible layer: CHECK/UNIQUE constraints, a **PostgreSQL exclusion constraint** (no overlapping published shows per venue, using `btree_gist` and a half-open `tstzrange`), and service-level rules under locks.
- All four concurrency tools in real use:
  - compare-and-set UPDATE (`publish_event`)
  - optimistic `version` (PATCH)
  - `SELECT FOR UPDATE` with a fixed lock order of event before show (`cancel_event`, `create_show`, `publish_show`)
  - DB constraints as the final arbiter
- State machine draft → published → cancelled, idempotent transitions, cascade cancel in one transaction.
- Ownership: drafts return 404 to non-owners, public resources return 403 to non-owners; the owner always comes from the token.
- 57 tests, including 4 real-thread race tests (each passed 10 out of 10 runs). Live run against real User and Event services.
- **Not yet:** publishing domain events (`show.published` etc.). Phase 7 adds the transactional outbox.

### Phase 7 — RabbitMQ and transactional outbox
- `libs/ticketing_events` (a reusable Django app):
  - `OutboxMessage` and `ProcessedMessage` tables in every service's own database.
  - `record_event()`, which refuses to run outside a transaction.
  - A relay using `FOR UPDATE SKIP LOCKED`, publisher confirms, `mandatory` routing and exponential back-off.
  - An idempotent consumer: a dedupe row in the same transaction, ack after commit, tolerant reader, reconnect loop.
  - Topology as code: topic exchange per producer, quorum queues, delivery limit 5, dead-letter queues.
- User Service publishes `user.tokens_revoked` and `user.deactivated`. Event Service publishes `event.published/updated/cancelled` and `show.published/cancelled` (with layout and prices).
- Event, Search and Booking consume `user.tokens_revoked`. `record_revocation` is now atomic (a Redis Lua script).
- Compose: 2 relays and 3 consumers as separate containers. CI: a `ticketing_events` job against real PostgreSQL and RabbitMQ.
- **Live results:**
  - Revocation reached the Event Service in **491 ms** (previously up to 5 min).
  - During a RabbitMQ outage the API kept working and the outbox delivered after recovery.
  - Two relays and two consumers running at once processed each message exactly once.
- Bugs found and fixed while building:
  - The consumer crashed on broker restart (reconnect loop added).
  - Signal handlers were registered off the main thread.
  - Duplicate detection was fragile.
  - pika 1.5 deprecated `BlockingConnection` (pinned 1.3.2).

### Phase 8 — Search Service and Elasticsearch indexing
- New `catalog` app in the Search Service:
  - `EventProjection` / `ShowProjection` tables: the service's own copy of the catalogue, built only from events.
  - Elasticsearch index `shows_v1` behind the alias `shows` (strict mapping, english analyser, lowercase normalizer, `scaled_float` prices, `geo_point`). `manage.py search_init` creates it idempotently at container start.
  - Handlers for `show.published`, `show.cancelled`, `event.published`, `event.updated`, `event.cancelled`. Each one locks the projection row, applies only newer versions, writes Elasticsearch while holding the lock, and commits.
  - `GET /api/v1/search`: public, `multi_match` with boosts and typo tolerance, city/category filters, only future shows, offset paging capped at 10,000.
- `ticketing_events`:
  - `TransientError`: outages are retried in place with back-off and never use up the delivery limit.
  - `CONSUMERS` setting: one process per queue (`consume_events --queue ...`).
- Event Service payloads gained `event.version` and `event.description` in `show.published`, and per-show versions in `event.cancelled`.
- Compose: a new `search-indexer` worker. CI: a dedicated Search job with an Elasticsearch service container (`REQUIRE_ELASTICSEARCH=1`, so the integration tests fail rather than skip).
- **Bug found:** Search and Booking had been missing `ticketing_events` in `INSTALLED_APPS` since Phase 7, so their consumers would have crashed on the first message. Fixed, and wiring tests now guard every service.
- **Live results** (real RabbitMQ + PostgreSQL, Elasticsearch down):
  - The indexer retried one message 6 times in place, past the delivery limit of 5, with 0 messages dead-lettered.
  - When a stub Elasticsearch endpoint came up, it created the index plus alias and indexed both shows, and the queue drained.
- **Not run here:** the 3 real-Elasticsearch tests (they run in CI and on your machine with `docker compose up elasticsearch`).
