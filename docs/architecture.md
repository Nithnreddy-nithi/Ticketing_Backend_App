# Architecture

Status: **Phase 1 design. §3 (auth flows) is implemented in the User Service (Phases 3–4); revocation propagation (§3.4) arrives in Phase 7.** The diagrams render on GitHub (Mermaid).

## 1. System context

```mermaid
flowchart LR
    C[API client<br/>curl / PowerShell / Locust] -->|REST + Bearer JWT| US[User Service :8001]
    C -->|REST + Bearer JWT| ES[Event Service :8002]
    C -->|REST| SS[Search Service :8003]
    C -->|REST + Bearer JWT| BS[Booking Service :8004]

    ES -. GET /.well-known/jwks.json<br/>cached, not per request .-> US
    SS -. JWKS cached .-> US
    BS -. JWKS cached .-> US

    US -- user.* events --> MQ[(RabbitMQ)]
    ES -- event.* / show.* events --> MQ
    BS -- booking.* events --> MQ
    MQ -- show/event events --> SS
    MQ -- show.published / show.cancelled --> BS
    MQ -- user.tokens_revoked --> ES
    MQ -- user.tokens_revoked --> SS
    MQ -- user.tokens_revoked --> BS
```

There is no API gateway. In development, clients call each service's port directly. In production, a load balancer or gateway would sit in front, but it would only route traffic. It would not do authentication, which stays inside each service.

## 2. Containers and data ownership

```mermaid
flowchart TB
    subgraph User Service
      U_API[Django/DRF API] --> U_DB[(users_db)]
      U_API --> U_OUT[outbox table]
      U_RELAY[outbox relay] --> U_OUT
    end
    subgraph Event Service
      E_API[Django/DRF API] --> E_DB[(events_db)]
      E_RELAY[outbox relay]
    end
    subgraph Search Service
      S_API[Django/DRF API] --> ESX[(Elasticsearch)]
      S_CONS[event consumer] --> ESX
      S_CONS --> S_DB[(search_db<br/>processed events, versions)]
    end
    subgraph Booking Service
      B_API[Django/DRF API] --> B_DB[(booking_db<br/>AUTHORITATIVE)]
      B_API --> R[(Redis<br/>locks, waiting room, cache)]
      B_CONS[event consumer] --> B_DB
      B_BEAT[Celery Beat + workers<br/>hold expiry, reconciliation] --> B_DB
    end
    U_RELAY --> MQ[(RabbitMQ)]
    E_RELAY --> MQ
    MQ --> S_CONS
    MQ --> B_CONS
```

Rules:
- Four databases live on one PostgreSQL server in development. Each service connects with **its own role**, and that role has `CONNECT` only on its own database. A cross-service query therefore fails with a permission error, so the rule is enforced and not merely agreed.
- Cross-service references are plain UUID columns (`organizer_id`, `user_id`, `show_id`, `event_id`). They have no foreign keys, and no service joins against another service's data.
- Redis keys are prefixed per service (`booking:`, `search:`, `auth:`). Only the Booking Service depends on Redis for its features. Other services use it only as a JWKS/revocation cache.

## 3. Authentication flows

### 3.1 Login

```mermaid
sequenceDiagram
    participant C as Client
    participant U as User Service
    participant DB as users_db
    C->>U: POST /api/v1/auth/login {email, password}
    U->>DB: SELECT user WHERE email = normalised
    U->>U: Argon2id verify (constant-time) · reject if inactive
    U->>U: sign access JWT with active private key (RS256, kid=k2)
    U->>U: refresh = 32 random bytes (base64url)
    U->>DB: INSERT refresh_token(family_id=new, token_hash=SHA256(refresh), expires_at)
    U-->>C: 200 {access, refresh, access_expires_in: 300}
```

Access token shape:

```json
// header
{ "alg": "RS256", "typ": "JWT", "kid": "2026-12-k2" }
// payload
{
  "iss": "ticketing-user-service",
  "aud": "ticketing-api",
  "sub": "8f6c2c8e-6a2e-4c43-9a0c-6b1d7b0c3f11",
  "role": "organizer",
  "jti": "0b9e4d3c-…",
  "iat": 1797012000,
  "exp": 1797012300
}
```

### 3.2 Decentralised verification (any other service)

```mermaid
sequenceDiagram
    participant C as Client
    participant B as Booking Service
    participant K as JWKS cache (in-process + Redis)
    participant U as User Service
    C->>B: POST /api/v1/holds  Authorization: Bearer <jwt>
    B->>B: parse header (no trust yet), read kid
    B->>K: key for kid?
    alt cache hit (normal case)
        K-->>B: public key
    else unknown kid and last refetch > 60 s ago
        B->>U: GET /.well-known/jwks.json
        U-->>B: {keys:[...]}
        B->>K: store keys (TTL 10 min)
    end
    B->>B: verify signature, alg∈{RS256}, iss, aud, exp/nbf ±30 s
    B->>K: revoked_before[sub]?
    B->>B: reject if iat < revoked_before
    B->>B: request.user = TokenUser(id=sub, role=role)
    B-->>C: 201 Created / 401 / 403
```

In the normal case, the User Service takes no part in the request at all. If it is down, verification continues with cached keys. Only *login* and *refresh* become unavailable.

### 3.3 Refresh rotation and reuse detection

```mermaid
sequenceDiagram
    participant C as Client
    participant A as Attacker
    participant U as User Service
    C->>U: POST /auth/refresh {R1}
    U->>U: lock row(hash R1) FOR UPDATE · R1 unused → mark used, issue R2 (same family)
    U-->>C: {access, R2}
    A->>U: POST /auth/refresh {R1}  (stolen copy)
    U->>U: R1 already used → REUSE DETECTED
    U->>U: revoke entire family (R2 too) + publish user.tokens_revoked?¹
    U-->>A: 401 token_reused
    C->>U: POST /auth/refresh {R2}
    U-->>C: 401 revoked → client must log in again
```

¹ Reuse revokes the family only. It does not cut off access tokens globally, because the legitimate user may have other devices. Phase 4 discusses whether to also publish a cut-off.

The `SELECT … FOR UPDATE` matters. Two legitimate concurrent refreshes (two browser tabs) would otherwise both "succeed" and fork the family. Phase 4 adds a small **grace window**: if the same token is re-presented within ~10 s by the same client, the request gets an idempotent replay of the already-issued pair, and family revocation does not fire.

### 3.4 Revocation propagation

```mermaid
sequenceDiagram
    participant Admin
    participant U as User Service
    participant MQ as RabbitMQ
    participant B as Booking Service
    Admin->>U: PATCH /admin/users/{id} {is_active:false}
    U->>U: TX: update user, revoke all refresh families,<br/>insert outbox(user.tokens_revoked{user_id, revoked_before=now})
    U->>MQ: relay publishes after commit
    MQ->>B: user.tokens_revoked
    B->>B: SET auth:revoked_before:{user_id} = ts (TTL = 2 × access TTL)
    Note over B: Tokens with iat < ts now get 401.<br/>If MQ is down: worst case is the token's remaining ≤ 5 min.
```

The TTL on the revocation key can be short. Once every token issued before the cut-off has expired, the key has nothing left to block.

### 3.5 Signing-key rotation timeline

```
t0  generate k2, publish in JWKS (k1, k2), keep signing with k1
t0+JWKS cache TTL (10 min)   every service has seen k2
t1  switch signing to k2
t1+access TTL (5 min)        no valid k1 tokens remain
t2  remove k1 from JWKS
```

If the order is reversed (sign with k2 before publishing it), each service hits an unknown `kid`, triggers a refetch, and adds latency. Without the refetch rule, those requests would fail outright.

## 4. Domain-event flow (transactional outbox)

```mermaid
sequenceDiagram
    participant O as Organizer
    participant E as Event Service
    participant DB as events_db
    participant R as Outbox relay
    participant MQ as RabbitMQ
    participant S as Search consumer
    participant B as Booking consumer
    O->>E: POST /shows/{id}/publish
    E->>DB: BEGIN · UPDATE show SET status=PUBLISHED, version=v+1 ·<br/>INSERT outbox(show.published, payload) · COMMIT
    R->>DB: SELECT unpublished FOR UPDATE SKIP LOCKED
    R->>MQ: publish (publisher confirms)
    R->>DB: mark published_at
    MQ->>S: show.published
    S->>S: skip if event_id seen OR version ≤ indexed version · else upsert doc
    MQ->>B: show.published
    B->>B: TX: create show_inventory + 50,000 show_seat rows (idempotent on show_id)
```

The outbox exists because "write to the DB, then publish to RabbitMQ" has two failure modes. A crash between the two steps loses the event. Publishing first and then failing the commit sends an event for something that never happened. The outbox makes the event part of the same transaction as the state change.

## 5. Booking flow for a high-demand show

```mermaid
sequenceDiagram
    participant C as Customer
    participant B as Booking API
    participant R as Redis
    participant P as booking_db
    C->>B: POST /shows/{id}/queue
    B->>R: ZADD queue:{show} NX score=arrival_ts member=user_id
    B-->>C: 202 {position}
    loop poll every few s
      C->>B: GET /shows/{id}/queue/status
    end
    Note over B,R: Celery Beat admits N users/s:<br/>ZPOPMIN → issue admission token (TTL 10 min)
    C->>B: POST /holds {show, seats[]} + admission token + Idempotency-Key
    B->>R: optional: SET lock:seat:{id} NX PX (Phase 14 experiment)
    B->>P: BEGIN · UPDATE show_seat SET status=HELD, hold_id=…<br/>WHERE id IN (…) AND status='AVAILABLE' · check rowcount == n · COMMIT
    B-->>C: 201 {hold_id, expires_at}
    C->>B: POST /holds/{id}/confirm {simulated_payment:"success"}
    B->>P: BEGIN · lock hold · verify not expired · seats HELD→BOOKED · insert booking · outbox · COMMIT
    B-->>C: 201 {booking_id}
```

Correctness comes from the **conditional UPDATE** together with a `rowcount` check, plus constraints. Phase 12 compares this with `SELECT … FOR UPDATE` and with optimistic versioning. Redis locks only reduce wasted database work.

## 6. Planned data models (sketch)

Fields are explained in full in the phase that implements each one.

**User Service**: `User(id UUID, email unique, password, role enum, is_active, tokens_valid_after, created_at)` · `RefreshToken(id, user_id FK, family_id, token_hash unique, created_at, expires_at, used_at, revoked_at, replaced_by_id)` · `SigningKey(kid, private_pem (encrypted at rest – env key), public_jwk, status: NEXT|ACTIVE|RETIRED, created_at)` · `OutboxMessage`

**Event Service**: `Venue(id, organizer_id, name, city, address, lat, lon)` · `Section/Row/seat ranges` (layout) · `Category` · `Event(id, organizer_id, category, title, description, status, version)` · `Show(id, event, venue, starts_at, ends_at, status, high_demand, version)` · `SeatCategoryPrice(show, category_code, price, currency)` · `OutboxMessage`

**Search Service**: ES index `shows_v{n}` behind alias `shows` · `ProcessedEvent(event_id PK)` · `AggregateVersion(aggregate_id PK, version)`

**Booking Service**: `ShowInventory(show_id PK, status, total, available, version)` · `ShowSeat(id, show_id, seat_label, section, category_code, price, status AVAILABLE|HELD|BOOKED, hold_id, booking_id, version)` with `UNIQUE(show_id, seat_label)` · `Hold(id, user_id UUID, show_id, status ACTIVE|CONFIRMED|EXPIRED|RELEASED, expires_at)` · `Booking(id, user_id UUID, show_id, hold_id UNIQUE, status CONFIRMED|CANCELLED, total)` · `BookingSeat(booking, show_seat)` · `IdempotencyRecord(user_id, key, request_hash, response, UNIQUE(user_id,key))` · `ProcessedEvent` · `OutboxMessage`

## 7. Failure scenarios (overview)

| Failure | Effect | Mitigation (phase) |
|---|---|---|
| User Service down | No login/refresh. Existing sessions keep working ≤ refresh TTL. | Cached JWKS (5). Access tokens remain verifiable. |
| JWKS cache cold + User Service down | New service instance cannot verify any token | Persist the last good JWKS in Redis as well as in-process (5) |
| RabbitMQ down | Events pile up in outboxes; search goes stale; revocations are delayed | Outbox retries (7). Revocation bounded by access TTL. |
| Consumer gets duplicate / old event | Double index or rollback to stale data | `event_id` dedupe + `aggregate_version` check (8–9) |
| Redis down | Waiting room and locks unavailable | Booking falls back to DB-only correctness. The waiting room *fails closed* for high-demand shows (18, 20). |
| Crash between hold and confirm | Seats stuck in HELD | `expires_at` + expiry sweeper + reconciliation (13, 17, 20) |
| Client retries confirm after timeout | Double charge / double booking | Idempotency-Key + `UNIQUE(hold_id)` on booking (16) |
| Stolen refresh token | Attacker session | Rotation + reuse detection revokes the family (4) |
| Private key leak | Forged tokens | Rotate the key, drop the leaked kid from JWKS, publish a global cut-off (4) |
