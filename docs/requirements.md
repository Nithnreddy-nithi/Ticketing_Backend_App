# Requirements

Status: **Phase 1 — written, not yet implemented.** Everything in this file is a *requirement or plan*; nothing here exists as running code yet.

## 1. Scope

Four independently deployable microservices in one monorepo:

| Service | Owns | Primary storage |
|---|---|---|
| User Service | Identities, credentials, roles, refresh tokens, signing keys | PostgreSQL `users_db` |
| Event Service | Venues, seating layouts, events, shows, seat categories, prices | PostgreSQL `events_db` |
| Search Service | Denormalised, searchable projection of published events/shows | Elasticsearch (+ PostgreSQL `search_db` for consumer bookkeeping) |
| Booking Service | Per-show seat inventory, holds, bookings, waiting room | PostgreSQL `booking_db` (authoritative) + Redis (assistive) |

Explicitly **out of scope**: separate auth service, payment service, notification service, frontend, Kafka, Kubernetes, API gateway. Payments are simulated by a request field. There is no email verification; registration is immediate.

## 2. Roles

Every user has exactly **one** role.

| Role | How you get it | Intent |
|---|---|---|
| `customer` | Default on self-registration | Search and book tickets |
| `organizer` | Granted by an admin (`PATCH /api/v1/admin/users/{id}/role`) | Create and manage **their own** venues/events/shows |
| `admin` | Seeded by a management command; never self-assignable | Manage any platform resource and any user |

A single enum column was chosen over a many-to-many roles/permissions model; see ADR-006 in `decisions.md`.

## 3. Authorization matrix

`own` = resource's `organizer_id` equals the token's `sub`.

| Action | Anonymous | Customer | Organizer | Admin |
|---|---|---|---|---|
| Register, log in, refresh | ✓ | ✓ | ✓ | ✓ |
| View/update own profile, change password, log out | – | ✓ | ✓ | ✓ |
| List/deactivate users, change roles | – | – | – | ✓ |
| Search events, autocomplete | ✓ | ✓ | ✓ | ✓ |
| View published event/show details | ✓ | ✓ | ✓ | ✓ |
| Create venue / event / show | – | – | ✓ | ✓ |
| Update, publish, cancel event or show | – | – | own | any |
| View draft events | – | – | own | any |
| View seat availability | ✓ | ✓ | ✓ | ✓ |
| Join waiting room, hold seats, confirm, cancel own booking | – | ✓ | – ¹ | – ¹ |
| View all bookings for a show | – | – | own show | any |
| Trigger reconciliation / index rebuild | – | – | – | ✓ |

¹ Organizers and admins may hold a separate customer account if they want to buy tickets. Keeping purchase rights on `customer` only keeps the waiting-room fairness rules simple.

## 4. Functional requirements

### 4.1 User Service
- **FR-U1** Register with email + password. Email is normalised (trimmed, lower-cased) and unique.
- **FR-U2** Passwords are hashed with Argon2id. Django's password validators enforce strength.
- **FR-U3** Login returns a short-lived **access token** (JWT, RS256, 5 min) and a long-lived **refresh token** (opaque, 14 days).
- **FR-U4** Refresh **rotates** the token: the old refresh token is consumed and a new one is issued in the same *family*.
- **FR-U5** **Reuse detection**: presenting an already-consumed refresh token revokes the whole family (the token was probably stolen).
- **FR-U6** Logout revokes the current refresh-token family. "Log out everywhere" revokes all families for the user.
- **FR-U7** Password change, deactivation and role change revoke all refresh tokens **and** publish a `user.tokens_revoked` domain event with a cut-off timestamp.
- **FR-U8** Public **JWKS** endpoint at `/.well-known/jwks.json`, which lists every currently valid public key with its `kid`.
- **FR-U9** Signing-key rotation without downtime: a new key is published before it signs anything, and the old key stays published until every token it signed has expired.
- **FR-U10** Admin user management: list, view, deactivate/reactivate, change role.

### 4.2 Decentralised authentication (Event, Search, Booking)
- **FR-A1** Each service verifies access tokens **locally** with cached public keys from JWKS. There is **no** per-request call to the User Service.
- **FR-A2** Verification checks the signature, `alg == RS256` (allow-list), `iss`, `aud`, `exp`/`nbf` with 30 s leeway, and that the required claims are present.
- **FR-A3** Unknown `kid` → the JWKS is re-fetched at most once per 60 s, then the token is rejected if the key is still unknown.
- **FR-A4** Each service keeps a local **revocation cut-off** per user (`revoked_before`). It is fed by `user.tokens_revoked` events and rejects tokens with `iat < revoked_before`.
- **FR-A5** The authenticated principal is built from claims only (`id`, `role`). There are no user-table lookups outside the User Service.

### 4.3 Event Service
- **FR-E1** Organizers create venues with a seating layout made of sections → rows → seat-number ranges.
- **FR-E2** Events have a category, an organizer (`organizer_id` as an external UUID reference) and a status lifecycle `DRAFT → PUBLISHED → CANCELLED`.
- **FR-E3** Shows are a schedule of an event at a venue, with a start/end time and pricing per seat category. Shows have their own lifecycle.
- **FR-E4** Publishing and cancellation emit domain events through a **transactional outbox**.
- **FR-E5** A published show's layout and prices become immutable (a new version is required). This prevents inventory drift in the Booking Service.

### 4.4 Search Service
- **FR-S1** Elasticsearch index of published events/shows: full text over title, description, performer, venue and city.
- **FR-S2** Autocomplete on event titles and venue names.
- **FR-S3** Filters: city/geo distance, category, date range, price range. Sorting: relevance, date, price. Pagination: `search_after` for deep pages and `from/size` for shallow ones.
- **FR-S4** Consumes Event Service domain events and tolerates **duplicates** (dedupe by `event_id`), **delays**, and **out-of-order** delivery (applied only if `aggregate_version` is newer).
- **FR-S5** Full **index rebuild** into a new index behind an alias, with zero-downtime alias swap. **Reconciliation** compares the index with Event Service state.

### 4.5 Booking Service
- **FR-B1** Builds per-show seat inventory from `show.published` events. The layout is carried in the event in compact form (row ranges, not 50,000 rows).
- **FR-B2** Seat availability per show, by section and category.
- **FR-B3** **Holds**: a customer holds 1–10 seats for 8 minutes. Holds expire automatically.
- **FR-B4** **Confirm** a hold with a simulated payment outcome (`success` | `failure`). Prices are snapshotted at hold time.
- **FR-B5** **Cancel** a confirmed booking, which releases its seats.
- **FR-B6** **No double booking, ever.** PostgreSQL constraints and row locks are the source of truth. Redis locks are an optimisation that may be wrong without breaking correctness.
- **FR-B7** **Idempotency**: mutating endpoints accept an `Idempotency-Key` header, scoped to `(user_id, key)`.
- **FR-B8** **Virtual waiting room** for shows flagged `high_demand`: users queue, are admitted at a controlled rate, and get an admission token required for hold requests.
- **FR-B9** `user_id` is stored as a UUID external reference. There is **no** foreign key to the User Service.
- **FR-B10** Inventory **reconciliation** between seat states, holds and bookings, plus repair of stuck states.

## 5. Non-functional requirements

| ID | Requirement | Target (learning-scale, single machine) |
|---|---|---|
| NFR-1 | Correctness | Zero double-booked seats under any concurrency or crash scenario |
| NFR-2 | Availability of auth | Event/Search/Booking keep authenticating while the User Service is down (cached JWKS) |
| NFR-3 | Revocation latency | ≤ 5 min worst case (access TTL); ≈ seconds when RabbitMQ is healthy |
| NFR-4 | Search freshness | Published changes searchable within ~5 s under normal operation |
| NFR-5 | Hold latency | p95 < 300 ms for admitted users at target load |
| NFR-6 | Delivery semantics | At-least-once delivery with idempotent consumers. Exactly-once is not claimed. |
| NFR-7 | Data ownership | Each service has its own database **and its own DB role** with no grants on other databases |
| NFR-8 | Observability | Structured JSON logs with a propagated `X-Request-ID`. Logs go to Elasticsearch/Kibana in Phase 22. |

## 6. Capacity estimation (hypothetical sell-out)

Assumptions: 50,000 seats, 1,000,000 interested users, bookings open at T0, an average of 2.5 seats per booking, a hold window of 8 min, a typical successful session of ~3 min.

**Arrival burst.** If 1 M users arrive in the first 60 s, that is **~16,700 requests/s** just to join. Without a waiting room, each of them loads a seat map (~5 reads) and tries to hold (~2 writes). That comes to ~80 k reads/s and ~33 k write attempts/s on **one show's rows**. A single PostgreSQL instance cannot absorb that, and almost all of those writes would fight over the same few thousand "best" seats.

**Demand vs supply.** 50,000 seats ÷ 2.5 = **~20,000 successful bookings** are possible. That leaves ≥ 980,000 users who *cannot* succeed, however fast the system is. The design goal is to tell them so cheaply and fairly, not to process them faster.

**Admission control sizing.** Suppose the waiting room admits **100 users/s**:
- Concurrently active users ≈ 100/s × 180 s ≈ **18,000**
- Hold attempts ≈ 100/s × 1.5 attempts ≈ **150 write tx/s**, comfortably within one PostgreSQL instance
- Bookings at ~70 % conversion ≈ 70/s → sell-out in **~20,000 / 70 ≈ 290 s ≈ 5 min**
- The queue drains at 100/s, so the 20,000th successful buyer is roughly the ~28,000th admitted user. The rest are told "sold out" from a Redis counter, without touching PostgreSQL.

**Waiting room storage.** 1 M queue entries in a Redis sorted set at ~100 bytes each ≈ **100 MB**. Fine for one Redis.

**Inventory rows.** 50,000 `show_seat` rows per show. A hold updates 1–10 rows. Index on `(show_id, status)` for availability, and a partial index for expiring holds.

These numbers decide the design: **queue first, then a bounded rate of strongly consistent writes.**

## 7. Assumptions & constraints
- Development runs on a single Windows machine with Docker Desktop. Commands are PowerShell.
- One PostgreSQL container hosts four databases (separate roles). One Redis, one RabbitMQ, one Elasticsearch node.
- Clocks are roughly synchronised (containers share the host clock). JWT checks allow 30 s leeway.
- Simulated user IDs are no longer needed. Real UUIDs come from the User Service.
