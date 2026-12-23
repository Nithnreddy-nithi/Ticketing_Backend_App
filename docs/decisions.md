# Architecture Decision Records

Short-form ADRs. Each one records the context, the decision, the alternatives considered and the consequences. Status values: **Accepted** (decided in Phase 1) or **Proposed** (to confirm in a later phase).

---

## ADR-001 Four services, split by data ownership and change rate — Accepted
**Context.** Identity, catalogue, search projection and inventory have different consistency needs and load profiles. During a sell-out, the Booking Service sees ~100× the write load of the others.
**Decision.** User, Event, Search and Booking services. Each has its own database, deployment and Docker image.
**Alternatives.** *Modular monolith* (simpler, and honestly the right default for a real product of this size, but it teaches nothing about distributed failure). *Separate auth service plus user-profile service* (excluded by scope).
**Consequences.** Cross-service data is eventually consistent. Every boundary needs an explicit contract (REST or event).

## ADR-002 Centralised identity, decentralised token verification — Accepted
**Context.** If every authenticated request called the User Service, it would become a synchronous dependency and a hot spot. At 16 k req/s during the burst, it would also fail first.
**Decision.** Only the User Service issues tokens. Other services verify JWTs locally with public keys fetched from JWKS and cached.
**Alternatives.** *Token introspection endpoint* (instant revocation, but adds a network hop per request and a single point of failure). *Shared HMAC secret (HS256)* (every service could forge tokens).
**Consequences.** Revocation is not instant (see ADR-005). The User Service can be down without breaking browsing or booking for logged-in users.

## ADR-003 RS256 with JWKS and `kid`-based rotation — Accepted
**Decision.** RSA-2048, RS256. Keys are identified by `kid`. JWKS is served at `/.well-known/jwks.json` with `Cache-Control: max-age=600`. Verifiers allow-list `RS256` only.
**Alternatives.** *ES256* (smaller, faster signatures; equally good, and RS256 was chosen only because it is the most widely documented). *EdDSA* (library support is still uneven).
**Consequences.** The allow-list blocks the classic `alg: none` attack and the RS/HS confusion attack. Rotation follows the timeline in architecture.md §3.5.

## ADR-004 Short-lived JWT access token + opaque rotating refresh token — Accepted
**Decision.** Access token: JWT, 5 min. Refresh token: 256-bit random opaque string, stored as a SHA-256 hash, 14-day lifetime, single use, grouped in a `family_id`. Reuse of a consumed token revokes the family.
**Alternatives.** *Refresh token as JWT* (as in `djangorestframework-simplejwt`). That needs server-side state for rotation anyway, so the self-contained format buys nothing. *Long-lived access tokens* (make revocation unworkable).
**Consequences.** Refresh requires a database row lock. The concurrent-refresh race gets a short grace window (Phase 4).

## ADR-005 Revocation via event-propagated per-user cut-off — Accepted
**Decision.** On password change, deactivation or role change, the User Service sets `tokens_valid_after` and publishes `user.tokens_revoked {user_id, revoked_before}` through its outbox. Every service stores `revoked_before` in Redis with a TTL of 2 × the access TTL. Tokens with `iat < revoked_before` are rejected.
**Alternatives.** *`jti` deny-list* (precise per token, but the list must reach every service and covers only tokens it already knows about). *Do nothing and rely on the 5-minute TTL* (acceptable for logout, not acceptable for "this admin was just demoted").
**Consequences.** When RabbitMQ is down, the worst case is still bounded by the access TTL. Logout alone does **not** publish a cut-off: it kills the refresh family, and the current access token lives ≤ 5 min. This trade-off is written down on purpose.

## ADR-006 Single role enum per user — Accepted
**Decision.** `role ∈ {customer, organizer, admin}` on the user row and in the JWT `role` claim. Fine-grained checks (ownership) happen in the owning service.
**Alternatives.** *Django groups/permissions* (do not travel well in a JWT and are overkill for three roles). *Scopes list* (can be added later as a `scope` claim without breaking anything).
**Consequences.** A role change needs a token cut-off so that a demotion takes effect within seconds.

## ADR-007 Argon2id for password hashing — Accepted
**Decision.** Django `Argon2PasswordHasher` (via `argon2-cffi`) as the first hasher. PBKDF2 is kept second so that old hashes are upgraded on login.
**Alternatives.** *PBKDF2* (Django's default; fine, but not memory-hard). *bcrypt* (72-byte input limit).
**Consequences.** Login is deliberately slow (~50–100 ms of CPU). The login endpoint needs rate limiting (Phase 3), or it becomes a CPU-exhaustion target.

## ADR-008 Shared verification library in the monorepo — Accepted (implemented Phase 5)
**Decision.** `libs/ticketing_auth` is a small installable Python package that holds JWKS caching, token verification, the DRF authentication class, role/ownership permission classes and the revocation check. Each service pins it in its own requirements.
**Alternatives.** *Copy the code into each service* (security fixes drift between copies). *A sidecar/gateway that verifies* (more infrastructure than this project needs).
**Consequences.** It is a shared dependency, but a library, not a runtime dependency. Services still deploy independently and may run different library versions for a while.

## ADR-009 REST for queries/commands, RabbitMQ for domain events — Accepted
**Decision.** One topic exchange per producing service (`user.events`, `event.events`, `booking.events`). Each consumer has its own durable queue and a dead-letter queue. Delivery is at-least-once, with publisher confirms and manual acks.
**Alternatives.** *Kafka* (replay and partition ordering are nice, but excluded by scope). *Redis Streams* (would mix concerns with the locking/queue Redis).
**Consequences.** Consumers must be idempotent and must tolerate reordering, so every event carries `event_id` and `aggregate_version`.

## ADR-010 Transactional outbox + relay — Accepted (implemented Phase 7, as a dedicated relay process instead of Celery Beat)
**Decision.** Each producing service writes events to an `outbox` table in the same transaction as the state change. A relay process (a Celery Beat task first, perhaps a dedicated loop later) publishes with `SELECT … FOR UPDATE SKIP LOCKED`.
**Alternatives.** *Publish in `transaction.on_commit`* (loses events if the process dies after commit). *CDC with Debezium* (more infrastructure).
**Consequences.** Publishing is delayed by the relay interval (~1 s). Duplicates are possible if the relay crashes after publishing and before marking the row, so consumers deduplicate.

## ADR-011 Event-carried state transfer for seat layout — Accepted
**Decision.** `show.published` carries the compact layout (sections → rows → seat ranges, category per range, price per category). The Booking Service expands it into `show_seat` rows.
**Alternatives.** *Notification + callback* (Booking calls `GET /internal/shows/{id}/layout`). That needs service-to-service auth and makes Booking depend on Event at publish time.
**Consequences.** Booking can build inventory with the Event Service offline. Payload size is a few KB, not 50,000 rows. The layout is immutable after publish (FR-E5).

## ADR-012 PostgreSQL is the authority for seat allocation; Redis assists — Accepted
**Decision.** Seat state transitions happen only through conditional UPDATEs and constraints in `booking_db`. Redis is used for the waiting room, admission tokens, caching and *experimental* locks.
**Consequences.** If Redis loses a lock (failover, expiry during a GC pause), the database still rejects the second writer. Phase 14 shows this failure on purpose.

## ADR-013 One PostgreSQL server, four databases, four roles (development) — Accepted
**Decision.** `infra/postgres/init.sql` creates `users_db`, `events_db`, `search_db` and `booking_db`, each owned by its own role, with `REVOKE CONNECT … FROM PUBLIC`.
**Alternatives.** *Four Postgres containers* (closer to production, but uses ~4× the RAM on a laptop).
**Consequences.** It is one failure domain in development. This difference from production is accepted and documented.

## ADR-014 Service-to-service calls — Proposed (decide in Phase 20)
**Context.** Reconciliation may need Booking → Event REST calls (for example, "is show X still published?").
**Options.** (a) A `service` role user that obtains tokens from the User Service with client credentials. (b) Reconcile only from consumed events plus an admin-triggered full resync event. Option (b) is preferred if it is sufficient.

## ADR-015 `libs/ticketing_common` for cross-cutting plumbing — Accepted (Phase 2)
**Decision.** A second small library holding env parsing, `X-Request-ID` middleware, the standard error handler and liveness/readiness views. It has no domain code. JWT verification stays in a separate `ticketing_auth` (Phase 5), so that a service can take one without the other.
**Alternatives.** Copy the code into each service. That is 4 × ~200 lines, and the error shape would drift. It was proven useful in Phase 3: a bug in the Http404 → error-code conversion was fixed once, for every service.
**Consequences.** Docker builds use the repo root as build context so `libs/` can be copied in.

## ADR-016 Revocation cut-off has whole-second precision — Accepted (Phase 4)
**Decision.** `tokens_valid_after = floor(now)`. Tokens with `iat < cut-off` are rejected.
**Why.** `iat` is an integer. A precise cut-off would reject a fresh login made in the same second as the revocation.
**Consequences.** A token issued in the same second *before* the revocation survives. The window is ≤ 1 s and pinned by a test. Event/Search/Booking must use the same comparison (Phase 5/7).

## ADR-017 Rate limiting fails open — Accepted (Phase 3)
**Decision.** If the throttle store (Redis) errors, allow the request and log a warning.
**Alternatives.** Fail closed: secure, but makes Redis a hard dependency of login.
**Consequences.** During a Redis outage, brute-force protection is off. Argon2's cost still limits the guessing rate.

## ADR-018 Refresh-race grace window via a shared replay cache — Accepted (Phase 4)
**Decision.** On a successful rotation, cache the issued pair under the old token's hash for 10 s, written before commit. A re-presented token within that window gets the identical pair back. After that, the family is revoked.
**Alternatives.** (a) No grace: concurrent tabs log users out. (b) Return 409 and have the client re-read storage: pushes complexity to every client. (c) Allow a sibling token: forks the family.
**Consequences.** The raw successor token sits in Redis for ≤ 10 s. An attacker replaying within 10 s of the legitimate rotation receives the same tokens as the user. This is accepted. Detection still triggers on any later reuse.

## ADR-019 JWKS caching policy — Accepted (Phase 5)
**Decision.** Three layers: process memory, then Redis (`auth:jwks`), then HTTP.
- Fresh for min(300 s, publisher's max-age).
- Unknown kid causes one refetch, rate-limited to 1 per 60 s per process.
- On fetch failure, serve stale keys for up to 6 h, with a 60 s back-off between attempts, then fail closed.
- Single-flight lock per process.
**Alternatives.** Fetch per request (that is introspection again). Never refresh (breaks rotation). Unlimited stale (a leaked key could live forever). No back-off (a User Service outage becomes a latency outage everywhere).
**Consequences.** The User Service sees about one JWKS request per service per 5 min. Authentication survives User Service outages for 6 h.

## ADR-020 Key unavailability is 503, not 401 — Accepted (Phase 5)
**Decision.** If no usable keys exist, return 503 `auth_unavailable`.
**Why.** 401 tells clients their token is bad. They would discard valid tokens and stampede the login endpoint. The status code must say whose fault it is.

## ADR-021 Secure-by-default permissions in services — Accepted (Phase 5)
**Decision.** `DEFAULT_PERMISSION_CLASSES = [IsAuthenticated]`. Public endpoints opt out with `AllowAny` explicitly.
**Consequences.** A forgotten permission fails closed (401), not open (data leak).

## ADR-022 Revocation check fails open; JWKS fails closed — Accepted (Phase 5)
**Decision.** If Redis is down, revocation cut-offs are skipped and logged. If keys are unavailable, requests are refused.
**Why.** A missed revocation is bounded by the 5-minute token TTL. Accepting tokens without verifying signatures has no bound.

## ADR-023 Concurrency tool per use-case — Accepted (Phase 6)
**Decision.** Compare-and-set UPDATE for single-row transitions, an optimistic `version` for user edits, `SELECT FOR UPDATE` for multi-row decisions, and DB constraints for cross-row invariants. Isolation stays at Read Committed.
**Alternatives.** Serializable everywhere: simpler reasoning, but every caller needs retry loops and abort rates rise under load.
**Consequences.** Each use-case documents its tool. Lock order is fixed: event before show.

## ADR-024 Exclusion constraint for venue scheduling — Accepted (Phase 6)
**Decision.** `EXCLUDE USING gist (venue_id WITH =, tstzrange(starts_at, ends_at, '[)') WITH &&) WHERE status = 'published'`.
**Why.** "No overlap" spans different rows, so an app check would suffer write skew under Read Committed. Requires `btree_gist` (a trusted extension).

## ADR-025 Venue layout is immutable — Accepted (Phase 6)
**Decision.** No edit endpoint for sections and rows. A changed layout means a new venue.
**Why.** Booking builds seat inventory from the layout. Mutating it under published shows would desynchronise inventory, and `capacity` (denormalised) stays correct by construction.

## ADR-026 409 for state conflicts, 422 for business-rule violations — Accepted (Phase 6)
**Decision.** 409: `version_conflict`, `invalid_state_transition`, `venue_double_booked`. 422: well-formed requests that break a rule (`prices_incomplete`, `show_in_past`, `venue_not_owned`). 400: malformed input.

## ADR-027 Dedicated relay and consumer processes, not Celery — Accepted (Phase 7)
**Decision.** `run_outbox_relay` and `consume_events` are plain management commands, each running in its own container.
**Alternatives.** A Celery Beat task polling the outbox: adds a scheduler and a result backend just to run a loop. Celery returns in Phase 17 for scheduled jobs.
**Consequences.** Each worker scales and restarts independently. Graceful SIGTERM handling and a reconnect loop are our responsibility (implemented).

## ADR-028 Topology declared centrally, queues created before their consumers exist — Accepted (Phase 7)
**Decision.** One `topology.py` lists every exchange, queue and binding. Every relay and consumer declares all of it (idempotent).
**Why.** Messages published to an exchange with no bound queue are dropped. Search and Booking consumers arrive later, and their events must wait.
**Consequences.** One file couples the services' queue names; it is reviewed like an API contract.

## ADR-029 Quorum queues, delivery limit 5, per-queue DLQ — Accepted (Phase 7)
**Decision.** `x-queue-type=quorum`, `x-delivery-limit=5`, `x-dead-letter-exchange=dlx` → `<queue>.dlq`. Unparseable messages are rejected straight to the DLQ.
**Consequences.** A broken handler can't block a queue forever. Note: requeue-based "peeking" counts toward the limit.

## ADR-030 Idempotent consumers: dedupe row in the same transaction, ack after commit — Accepted (Phase 7)
**Decision.** Insert `processed_messages(event_id)` in a savepoint, run the handler, commit, then ack. A duplicate key → skip and ack.
**Consequences.** At-least-once delivery becomes effectively-once processing. Side effects outside the DB (Redis) must be idempotent themselves.

## ADR-031 Search keeps a PostgreSQL projection; Elasticsearch is derived — Accepted (Phase 8)
**Context.** One show document needs data from two aggregates (event + show) that arrive in separate, possibly out-of-order messages. Versions must be compared reliably.
**Decision.** Handlers update `event_projections` / `show_projections` under `SELECT … FOR UPDATE`, apply only `aggregate_version > stored`, then render the document from the rows and write it to Elasticsearch **before commit, while holding the lock**.
**Consequences.** Ordering uses the same tools as Phase 6. A rebuild (Phase 9) reads rows, not months of messages. An ES failure rolls back the row and the dedupe record, so the message is retried. If ES accepts a write but the commit then fails, the retry rewrites the same document: idempotent. Rejected alternative: ES `version_type=external` alone. It can't merge two aggregates, and a delete loses the version (tombstone handling becomes complicated).

## ADR-032 Search contains only bookable shows — Accepted (Phase 8)
**Decision.** Cancelled shows are deleted from the index (missing = fine). The projection row keeps `status=cancelled` + version as the tombstone, so a late `show.published` is recognised as stale. Past shows stay indexed but are filtered by `starts_at >= now/m` (cached per minute). Phase 9 can purge them.

## ADR-033 Read and write through an alias — Accepted (Phase 8)
**Decision.** The alias `shows` points to `shows_v1` (`is_write_index`). The code never names a concrete index. **Consequences.** Phase 9 can build `shows_v2` and swap the alias atomically with zero downtime.

## ADR-034 TransientError: retry outages in place, not via redelivery — Accepted (Phase 8)
**Context.** With a delivery limit of 5, a 2-minute Elasticsearch outage would dead-letter every good message.
**Decision.** Handlers classify failures. Connection errors, timeouts and 429/502/503/504 become `TransientError`, and the consumer sleeps with back-off (via `connection.sleep`, so heartbeats continue) and retries the same delivery. **Consequences.** One stuck message pauses its queue (by design: order is preserved and there's nothing useful to do while ES is down). Bugs still reach the DLQ.

## ADR-035 One consumer process per queue — Accepted (Phase 8)
**Decision.** `TICKETING_EVENTS["CONSUMERS"]` maps queue → handlers. `consume_events --queue X`. **Consequences.** A retrying indexer never delays token revocations, and each process can be scaled and monitored separately.
