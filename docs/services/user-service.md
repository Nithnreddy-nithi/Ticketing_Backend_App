# User Service — In-Depth Guide

Status: **implemented in Phases 3–4.** 61 tests pass against PostgreSQL 16. Not yet implemented: event publishing of `user.tokens_revoked` (Phase 7) and the cleanup job for expired refresh rows (Phase 17).

## 1. Responsibilities and boundaries

| Owns | Does NOT do |
|---|---|
| Users, password hashes, roles, account status | Verify tokens on behalf of other services (no introspection endpoint) |
| RSA signing keys (private halves never leave this DB) | Store anything about events or bookings |
| Refresh tokens and their families | Email verification / password reset mail (no notification service) |
| JWKS publication | |

Other services depend on it only for **`GET /.well-known/jwks.json`**, and even that is cached. Login and refresh stop if it is down. Authenticated traffic elsewhere keeps flowing.

## 2. Code map

```
services/user_service/
├── config/settings.py         all auth knobs: TTLs, grace window, JWKS max-age, throttle rates
├── accounts/                  Phase 3
│   ├── models.py              User, Role, UserManager, normalize_email
│   ├── services.py            register_user, change_password, set_user_active, change_role
│   ├── serializers.py         input validation (password cap 128), output shapes
│   ├── permissions.py         IsAdminRole
│   ├── throttling.py          FailOpenScopedRateThrottle
│   └── views.py / urls.py     thin HTTP layer
└── tokens/                    Phase 4
    ├── models.py              SigningKey, RefreshToken
    ├── keys.py                generation, Fernet encryption, rotation, JWKS
    ├── access.py              issue/decode RS256 access tokens
    ├── refresh.py             rotation, reuse detection, grace replay, logout
    ├── revocation.py          revoke_all_sessions (the single cut-off function)
    ├── authentication.py      DRF JWTAuthentication for this service's own endpoints
    ├── views.py / urls.py     login, refresh, logout, logout-all, JWKS, key admin
    └── management/commands/   ensure_signing_key, rotate_signing_key
```

Layering rule: **views → services → models**. Views parse and render. Business rules live in `services.py`, `refresh.py`, `keys.py` and `revocation.py`, so management commands and tests use exactly the same rules.

## 3. Data model

### `users`
| Column | Why |
|---|---|
| `id UUID PK` | Leaves the service as JWT `sub`, `Booking.user_id` and `Event.organizer_id`. A sequential int would leak user counts and invite enumeration. |
| `email UNIQUE` + `CHECK (email = lower(email))` | The app lower-cases the whole address, and the DB refuses anything that slipped past (raw SQL, bulk import). UNIQUE is also the only race-proof duplicate check. |
| `password` | Django hash string `argon2$argon2id$v=19$m=102400,t=2,p=8$salt$hash`. Algorithm and parameters are stored in the hash, which is how upgrades work. |
| `role` + `CHECK role IN (...)` | One role per user (ADR-006). |
| `is_active` | Deactivation instead of deletion: bookings in another service reference this UUID forever. |
| `tokens_valid_after` | Revocation cut-off, whole seconds. Access tokens with `iat` earlier than this are rejected. |
| `last_login`, `date_joined`, `updated_at` | Audit. |

### `signing_keys`
`kid PK`, `private_key_encrypted BYTEA` (a Fernet token wrapping a PKCS#8 PEM), `public_key_pem`, `status next|active|retired`, timestamps.
Two **partial unique indexes** (`WHERE status='active'` and `WHERE status='next'`) mean there can never be two active keys. This holds even if two containers bootstrap at the same moment.

### `refresh_tokens`
`token_hash UNIQUE` (SHA-256 of the raw token), `family_id` (one per login), `used_at`, `revoked_at` + `revoked_reason`, `replaced_by` (the chain), `expires_at`, `user_agent`, `ip_address`.
- **Why SHA-256 here but Argon2 for passwords?** Passwords have low entropy, so a fast hash can be brute-forced and a slow one is needed. A refresh token is 256 random bits, so brute force is impossible, and a fast hash keeps refresh cheap.
- **Why store a hash at all?** If the table leaks, the attacker cannot use a single token from it.

## 4. Flows, step by step

### 4.1 Registration
1. The serializer validates email format and password strength (length ≥ 10, not common, not numeric, not similar to email/name). Password length is capped at 128: Argon2 work grows with input, so an uncapped field is a CPU-exhaustion vector.
2. `register_user` INSERTs inside a savepoint. There is **no `exists()` pre-check**, because two concurrent requests would both pass it. A UNIQUE violation becomes **409 `email_taken`**.
3. A `role` field in the body is ignored, because the serializer does not declare it.

Trade-off: 409 reveals that an email is registered (user enumeration). Real products often answer "check your inbox" either way, which needs email, and that is out of scope.

### 4.2 Login
`authenticate(request, email=..., password=...)` → Django `ModelBackend`:
- `get_by_natural_key` normalises the email, so login is case-insensitive.
- For an **unknown** email it still runs the password hasher once. Response time is then about the same for "no such user" and "wrong password", so timing reveals nothing.
- It rejects inactive users **after** the password check, so all three failures return the same **401 `invalid_credentials`**.
- If the stored hash uses an older hasher (PBKDF2), it re-hashes with Argon2id. This is tested.

Then `issue_token_pair` creates a new family and returns `{access_token, expires_in, refresh_token, refresh_expires_at, token_type}`.

### 4.3 Access token
```
header  {"alg":"RS256","kid":"20261217-ddccfa6d","typ":"JWT"}
payload {"iss":"ticketing-user-service","aud":"ticketing-api","sub":"<uuid>","role":"customer",
         "jti":"<uuid>","iat":1797528117,"exp":1797528417}
```
There is no email or other personal data in it: a JWT is only base64-encoded, so anyone holding it can read it.

**Verification (`decode_access_token`)**
1. Read `kid` from the *unverified* header.
2. Look the key up in **our** store. Keys are never fetched from URLs inside the token (`jku`/`x5u`).
3. `jwt.decode(..., algorithms=["RS256"])`. The algorithm comes from our configuration, not from the token. This blocks `alg:none`, and it blocks the **RS→HS confusion attack**, where an attacker signs with HMAC using the public key as the secret. Both attacks have tests.
4. Check `iss`, `aud`, `exp` with 30 s leeway, and that every required claim is present.
5. In this service only: load the user, reject if inactive, reject if `iat < tokens_valid_after`.

### 4.4 Refresh rotation (the core of Phase 4)
```
BEGIN
  SELECT ... FROM refresh_tokens WHERE token_hash = $1 FOR UPDATE   -- row lock
  revoked?  → 401 refresh_revoked
  expired?  → 401 refresh_expired
  user inactive? → 401 user_inactive
  used_at IS NULL:                       -- normal path
      INSERT successor (same family)
      UPDATE current SET used_at=now(), replaced_by=successor
      cache.set("refresh-replay:<hash>", pair, 10s)    -- BEFORE commit
      COMMIT → 200 pair
  used_at within 10 s AND replay entry exists:
      COMMIT → 200 the SAME pair         -- second tab, not a thief
  otherwise:
      UPDATE family SET revoked_at=now() -- reuse detected
      COMMIT  ← must commit first
  → 401 refresh_reused
```
Three subtle points, each covered by a test:
1. **`FOR UPDATE`** turns a race into a queue. Without it, two tabs both see `used_at IS NULL`, both create successors, and the family forks.
2. **The replay entry is written before COMMIT.** The waiting request acquires the lock only after commit, and by then the entry exists. If it were written in `on_commit`, there would be a tiny window where the second tab finds nothing, calls it theft, and logs out a legitimate user.
3. **Raise only after the atomic block.** Raising inside it rolls back the family revocation, and the stolen token keeps working. The test suite plants this bug and confirms the test fails.

The replay cache **must be shared between processes** (Redis). With per-process memory, tab 2 could land on another gunicorn worker and see no entry. The live smoke test used two workers.

If Redis is down, the grace window disappears, but rotation and reuse detection still work, because they are database-only. This is tested.

### 4.5 Revocation (`revoke_all_sessions`)
It is called by password change, deactivation, role change and logout-all, always inside the caller's transaction:
1. `tokens_valid_after = floor(now)` cuts off every access token issued so far.
2. All live refresh tokens for the user get `revoked_at` and a reason.
3. *(Phase 7)* It will write `user.tokens_revoked` to the outbox for the other services.

**Why whole seconds:** `iat` is an integer. A microsecond cut-off would reject a fresh login that happens in the same second as the revocation. The price is that a token issued in that same second, *before* the revocation, also survives. This window of at most 1 s has its own test, so a change in semantics cannot slip in unnoticed.

Plain **logout** revokes only that refresh family. The access token in hand stays valid for up to 5 minutes (ADR-005).

### 4.6 Signing-key lifecycle
```
ensure_active_key (container start) ─► ACTIVE k1
generate_next_key  ─► k2 NEXT   (in JWKS, signs nothing)
   … wait ≥ JWKS max-age (300 s) …        activate refuses earlier unless force
activate_next_key  ─► k1 RETIRED, k2 ACTIVE   (retire FIRST: partial unique index)
   … wait ≥ access TTL + leeway …         prune refuses earlier
prune_retired_keys ─► k1 deleted, leaves JWKS
```
Private keys are encrypted with Fernet using `SIGNING_KEY_ENCRYPTION_KEY`, which comes from the environment. A database backup alone cannot forge tokens. Decrypted keys are cached per `kid` in-process, because a kid's key never changes.

**Compromised key response:** generate, then activate with `--force`, then prune the leaked kid immediately (with `--force` semantics, accepting that its tokens die early), then publish a global cut-off (Phase 7).

## 5. Failure modes

| Failure | Behaviour | Why |
|---|---|---|
| PostgreSQL down | `/health/ready` returns 503, all endpoints 5xx | It's the source of truth, so it is a critical check |
| Redis down | Login/register work. Rate limiting is off (logged). Refresh grace window is off. | Fail-open throttle (ADR-017). Replay is best-effort. |
| RabbitMQ down | No effect yet. Phase 7: events wait in the outbox. | Optional readiness check |
| Two replicas start together | One creates the active key, the other reads it | Partial unique index + IntegrityError handling |
| Concurrent duplicate registration | Exactly one succeeds | UNIQUE constraint, tested with 5 threads |
| Concurrent refresh, same token | Both get the identical pair, no revocation | Row lock + pre-commit replay entry, tested with 2 threads |
| Refresh token stolen and used later | Whole family revoked on the second use | Reuse detection |
| Huge password body | 400 before hashing | `max_length=128` |
| Malicious `X-Request-ID` | Replaced with a fresh ID | Validation regex (log-injection defence) |

## 6. Configuration reference

| Setting / env | Default | Effect |
|---|---|---|
| `ACCESS_TOKEN_TTL_SECONDS` | 300 | Access lifetime, and the worst-case revocation delay in other services |
| `REFRESH_TOKEN_TTL_SECONDS` | 1,209,600 (14 d) | Sliding per-token lifetime |
| `REFRESH_REUSE_GRACE_SECONDS` | 10 | Window in which reuse is treated as a race |
| `JWKS_MAX_AGE_SECONDS` | 300 | Cache-Control on JWKS, and the minimum wait before activation |
| `JWT_ISSUER` / `JWT_AUDIENCE` | ticketing-user-service / ticketing-api | Must match the verifiers' settings (Phase 5) |
| `SIGNING_KEY_ENCRYPTION_KEY` | dev Fernet key | Refused when `DJANGO_DEBUG=false` |
| `THROTTLE_LOGIN/REGISTER/REFRESH` | 10/5/30 per min | Per client IP |

## 7. Known limitations (intentional, revisited later)
- Refresh lifetime is sliding with no absolute family cap. A family can live forever if used every 13 days. A `family_expires_at` cap is a small later addition.
- The throttle keys on `REMOTE_ADDR` only. Behind a proxy, every user shares one IP. Trusting `X-Forwarded-For` needs a known proxy chain.
- The login throttle is per IP, not per account, so a distributed brute-force against one account is not limited. Argon2's cost is the remaining defence.
- Expired refresh rows are never deleted yet (cleanup task in Phase 17).
