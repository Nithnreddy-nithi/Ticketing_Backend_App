# Chapter 07 — Decentralised Authentication (Phase 5)

**Goal:** Event, Search and Booking must know *who is calling* on every request **without asking the User Service**. They verify the token themselves, using public keys they fetched once and cached.

Folder: `libs/ticketing_auth/` (a library, installed into each service's image).

```
libs/ticketing_auth/src/ticketing_auth/
├── app_settings.py    settings with safe defaults (TICKETING_AUTH in Django settings)
├── jwks.py            fetch + cache public keys: memory → Redis → HTTP     ← the hard part
├── verifier.py        verify a token: alg, kid, signature, iss, aud, exp, claim shapes
├── revocation.py      per-user cut-offs in Redis (iat < cut-off → revoked)
├── principal.py       TokenUser: request.user built from claims (no users table)
├── authentication.py  DRF plug-in: header → verify → revocation → TokenUser; 401 vs 503
├── permissions.py     IsCustomer, IsOrganizerOrAdmin, IsAdmin, IsOwnerOrAdmin
├── views.py           GET /api/v1/auth/whoami (diagnostic)
└── testing.py         throwaway keys + token factory for service tests
```

---

## 1. The problem, concretely

During the sell-out scenario, Booking receives thousands of requests per second. If each one called the User Service ("is this token valid?"):

| Problem | Effect |
|---|---|
| Extra network hop on every request | +1–5 ms latency everywhere |
| User Service load = sum of all other services' load | It becomes the bottleneck and fails first |
| User Service down → **every** service rejects every logged-in user | One outage becomes a total outage |

**Decentralised verification** removes all three. Each service holds the User Service's **public** keys and checks signatures locally. The User Service is contacted only to fetch keys: about once every 5 minutes per service, not once per request.

### Proved live
```
41 authenticated calls to Event + Booking  →  2 JWKS requests reached the User Service (one per service)
User Service stopped                       →  Event 200, Booking 200
Event restarted with empty memory, User Service still down → 200 (keys from Redis)
```

---

## 2. Why a library and not copy-paste (ADR-008)

Token verification is **security-critical** and must behave **identically** everywhere. Three copies would drift: someone fixes a bug in Booking and forgets Event. A library has one implementation, one test suite (43 tests), and each service just pins and installs it.

**Why a separate library from `ticketing_common`?** `ticketing_common` is plumbing with no security role. Keeping auth separate means its dependencies (PyJWT, cryptography) and its review bar don't leak into everything.

**Why the User Service doesn't use it:** the User Service owns the keys and the users table. It verifies against its own database, which gives **instant** revocation and roles read from the DB (chapter 03 §6). Other services can't do that, by design: they don't own user data.

---

## 3. The JWKS client (`jwks.py`): five goals, in priority order

1. **Normal requests make zero network calls.**
2. **Key rotation is picked up automatically.**
3. **User Service down ≠ authentication down**, and not slow either.
4. **Forged tokens can't make us hammer the User Service.**
5. **A fresh container works even while the User Service is down.**

### 3.1 Three cache layers
```
per-process memory (_Snapshot) → shared Django cache "auth:jwks" (Redis) → HTTP GET JWKS_URL
   ~0.001 ms, private to a worker     ~0.5 ms, shared, survives restarts       ~ms, source of truth
```
- **Memory**: gunicorn runs several *processes*, and each has its own copy.
- **Redis**: when worker A fetches, it stores the JWKS in Redis. Worker B, or a restarted container, reads it there instead of calling the User Service. That's why 41 calls caused only 2 fetches, and why the restarted Event worked during the outage.
- **HTTP**: only when both caches are stale or missing.

### 3.2 Freshness: how long keys count as "fresh"
```python
ttl = JWKS_CACHE_SECONDS (300)
if Cache-Control: max-age=N present:  ttl = min(ttl, N)
```
The User Service may ask for a **shorter** cache time, never a longer one. Our own cap is the safety limit, because a misconfigured header shouldn't make us cache keys for a week.

### 3.3 Unknown `kid` → one refetch (rotation support)
When the User Service activates a new key, tokens arrive with a `kid` we don't know yet. `get_key()` refetches the JWKS once and finds it. This works together with chapter 03 §11: the User Service publishes a key **5 minutes before** using it, so in normal operation caches already contain it and this refetch is a safety net.

### 3.4 Rate-limiting unknown-kid refetches (anti-DoS)
An attacker sends tokens with random `kid`s: `forged-1`, `forged-2`, … If every unknown `kid` triggered a fetch, each junk request would cause an HTTP call to the User Service. **We'd become an amplifier** that turns cheap junk into load on our own identity provider.

Rule: at most **one forced refetch per 60 s per process**, and a fresh successful fetch also counts. Test: `test_unknown_kid_refetch_is_rate_limited` sends 50 forged kids, and the server sees **zero** extra fetches.

Bonus defence in `verifier.py`: the `alg` header is checked **before** key lookup, so `alg: none` tokens never even reach the JWKS client (`test_foreign_alg_does_not_cost_a_jwks_refetch`).

### 3.5 Stale-while-unavailable
When keys go stale and the User Service doesn't answer:
- If the last good keys are less than `fresh_until + JWKS_STALE_SECONDS` (6 h) old → **keep using them** and log a warning.
- Beyond that → **fail closed**: `JWKSUnavailable` → HTTP **503**.

**Why is serving stale keys safe?** Public keys don't expire by themselves. The only risk is missing a rotation, and a rotation makes the *new* key necessary, not the old one invalid. The exception is an **emergency revocation of a leaked key**, which we can't learn about while the publisher is down anyway. 6 hours bounds that risk.

### 3.6 Back-off after a failure
Without back-off, during a User Service outage **every** request on a stale cache would try to fetch, wait for the 2-second connect timeout, and then fall back to stale keys. The outage of one service becomes a **2-second latency outage** for all others.

So after a failed fetch, no new attempt is made for 60 s, and stale keys are served instantly. Test: `test_user_service_down_with_stale_cache_serves_stale_and_backs_off` makes 20 requests during back-off: zero network attempts, all succeed.

### 3.7 Single-flight locking (thundering herd)
A fresh container receives 20 requests at the same instant. All 20 see an empty cache. Without coordination: **20 simultaneous fetches** (a "thundering herd"). With 50 containers restarting during a deploy, that's 1,000 requests hitting the User Service at once.

```python
with self._lock:                         # only one thread fetches
    snap = self._snapshot
    if snap and snap.fetched_at >= started:   # someone fetched while I waited?
        return snap                          #   → reuse it, don't fetch again
    ... fetch ...
```
This is **double-checked locking**: check, take the lock, check **again**, and only then act. Test: `test_concurrent_cold_start_fetches_exactly_once` uses 20 threads and a barrier: exactly **1** HTTP fetch, all 20 succeed.

### 3.8 Two real bugs the tests caught while building this
1. **Waiters failed instead of waiting.** The first version checked "was a fetch attempted recently?" *before* taking the lock. Thread 1 started fetching; threads 2–20 saw "attempted just now", skipped the lock, found no keys and raised → **19 requests got 503** on every cold start. The fix: always go through `_refresh()`, which **waits** on the lock and then reuses the result.
2. **One timer doing two jobs.** One `_last_attempt` timestamp served both the *failure back-off* and the *unknown-kid rate limit*. Consequence: after a normal 10-second cache expiry, a refresh was blocked for 60 s. The fix: two timers, `_backoff_until` (set only on failure) and `_last_forced` (unknown-kid refetches).

Both were found by tests that simulate real conditions: a fake clock, a real HTTP server, real threads. Neither would show up in a quick manual check.

### 3.9 Defensive parsing
- The response body is capped at 1 MB (a JWKS is a few KB). A hijacked endpoint can't exhaust memory.
- Non-RSA keys, encryption keys (`use: enc`) and foreign algorithms are **skipped**, not fatal. A future EC key in the set must not break every service.
- HTTP 500, invalid JSON or a missing `keys` list are all treated as a failed fetch.

---

## 4. The verifier (`verifier.py`): ordered from cheapest to most expensive

```
1. parse header          (malformed → 401)
2. kid present?          (no → 401)
3. alg in ["RS256"]?     (no → 401)   ← before ANY lookup
4. key = jwks.get_key(kid)            (unknown → 401; no keys at all → 503)
5. jwt.decode: signature, iss, aud, exp/iat ±30 s, required claims
6. claim shapes: sub is a UUID, role ∈ {customer, organizer, admin}, iat is an int
```
**Why step 6, if the token is validly signed?** Signed ≠ sensible. A bug in the issuer, or a future issuer for a different system sharing keys, could produce `"role": "superuser"` or a non-UUID `sub`. Downstream code would then crash or, worse, misbehave. Validating the shapes we depend on is cheap insurance.

All failures map to the same codes the User Service uses (`token_invalid`, `token_expired`), so clients handle every service identically.

---

## 5. 401 vs 503: who is at fault?

| Situation | Status | What the client should do |
|---|---|---|
| Token bad, expired, forged, revoked | **401** | Refresh, or log in again |
| We can't obtain keys (User Service down > 6 h, Redis empty) | **503** `auth_unavailable` | **Keep the token** and retry later |

If we returned 401 when *we* are broken, well-behaved clients would discard valid tokens and force everyone to log in again, which would also hit the struggling User Service with a login storm. **Status codes must say whose fault it is.**

(Implementation detail: DRF's authentication machinery re-raises any `APIException`, so raising our `AuthUnavailable(APIException)` with `status_code = 503` from `authenticate()` works.)

---

## 6. Revocation outside the User Service (`revocation.py`)

The User Service enforces cut-offs from its database. The other services need the same information without access to that database:

```
Redis key  auth:revoked_before:<user_id>  =  <unix seconds>
check      claims["iat"] < revoked_before  →  401 token_revoked
```
Same comparison as the User Service (ADR-016), so behaviour is identical everywhere.

**Who writes the key?** In Phase 7, a consumer of the `user.tokens_revoked` event calls `record_revocation()`. Today, only tests do. **Honest gap:** right now, if an admin demotes an organizer, the User Service rejects their old token immediately, but Event and Booking accept it until it expires (≤ 5 min). Phase 7 closes this.

**Design details:**
- **Keep the latest cut-off.** Events can arrive out of order (Phase 9 explains why). `record_revocation(user, 2000)` followed by a late `record_revocation(user, 1000)` must keep 2000. Tested.
- **Expiry:** the key lives 900 s (> 300 s token TTL + leeway). After that, every token issued before the cut-off has expired anyway, so the key would block nothing.
- **Redis down → fail open.** We can't read cut-offs, so we accept the token and log. The exposure is bounded by the 5-minute TTL. Failing closed would turn a Redis blip into a 401 storm that logs out the whole platform. (Compare with the JWKS: there, failing *open* would mean accepting unverified tokens, which is never acceptable. That's why JWKS fails *closed*.)
- **Known race:** get-then-set isn't atomic; two simultaneous events could keep the smaller value. Phase 7 makes it atomic.

---

## 7. `TokenUser`: a user without a users table

```python
@dataclass(frozen=True)
class TokenUser:
    id: uuid.UUID
    role: str
    claims: Mapping
    is_authenticated = True
```
Event and Booking **do not own user data** (ADR-001). So `request.user` is not a Django model. It's exactly what the token proves: an id and a role. There's no email or name; if a service ever needs those, it must ask the User Service (or receive them via events), which makes the dependency explicit.

- `frozen=True` makes it immutable, so code can't accidentally change `request.user.role`.
- `claims` is wrapped in `MappingProxyType`, a read-only view.
- `is_authenticated`, `pk` and `is_anonymous` exist because DRF (throttling, permissions) and Django **duck-type** on them. Any object with these attributes works as a user.

---

## 8. Permissions (`permissions.py`): role vs ownership

```
has_permission(request, view)            → "may this KIND of caller use this endpoint?"   (role)
has_object_permission(request, view, obj) → "may THIS caller touch THIS object?"           (ownership)
```
An organizer may update events (role), but **only their own** (ownership). Both checks are needed. A classic vulnerability is checking only the role, so any organizer can edit any event by changing the ID in the URL. That's called **IDOR** (Insecure Direct Object Reference).

`IsOwnerOrAdmin` compares `obj.<owner_field>` with `request.user.id`:
- Event Service views will set `owner_field = "organizer_id"`.
- Booking views will set `owner_field = "user_id"`.
- Admins bypass.

These are plain UUID comparisons: no foreign keys, no user lookups, consistent with data ownership. DRF only calls `has_object_permission` from `get_object()`, so views must fetch objects through it. Phase 6 shows this in practice.

---

## 9. Secure by default

Service settings now say:
```python
"DEFAULT_AUTHENTICATION_CLASSES": ["ticketing_auth.authentication.JWTAuthentication"],
"DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
```
Every new endpoint **requires a token unless it explicitly says `AllowAny`**. The opposite default (open unless someone remembers to add a permission) leaks data the first time someone forgets. Public endpoints (search, availability) will opt out explicitly, visibly, in code review.

Health endpoints stay public because they are plain Django views, outside DRF.

---

## 10. Testing without a User Service (`testing.py`)

```python
install_test_keys()                       # generate an RSA key, preload the JWKS client
token = make_token(role="organizer", sub=some_uuid, iat=..., ttl=..., drop=("exp",))
```
Service tests create real RS256 tokens signed by a **throwaway test key**, and the JWKS client is preloaded with its public half. Tests run in milliseconds, never touch the network, and can produce any token shape: expired, missing claims, wrong audience, unknown `kid`.

The **library's own** tests go further: a **real HTTP server** in a thread plays the User Service (it can go "down", return 500, send `Cache-Control`), and a **fake clock** jumps 5 minutes or 6 hours instantly, so expiry, back-off and the stale window are tested in seconds.

**Pitfall we hit:** helpers named `test_jwks()` and `test_private_key()` were *collected by pytest as tests*, because pytest runs every function named `test_*` that it finds in a test module, including imported ones. Renamed to `fake_jwks()` / `fake_private_key()`.

---

## 11. Also fixed in this phase: a flaky Phase 4 test

While re-running all suites, `test_documented_one_second_window…` failed **2 times in 20 runs**. The cause: it decided "same second?" by taking a **third** clock reading instead of reading the token's real `iat`. When a second boundary fell between issuing and revoking, the token was (correctly) revoked, but the test expected it to survive. Now it decodes the token's `iat`, and it passed 40 out of 40 runs.

**Lesson:** a test that reads the clock several times can disagree with itself. Capture the value once, or read it from the artifact under test.

---

## Self-check
1. Name the three cache layers of the JWKS client, and what each one buys you.
2. Why are unknown-kid refetches rate-limited? What attack does that stop?
3. Why does the verifier check `alg` before looking up the key?
4. Explain double-checked locking and the thundering-herd problem it prevents.
5. Why is serving stale public keys acceptable, and why only for 6 hours?
6. What would go wrong without back-off after a failed fetch?
7. When does the API return 503 instead of 401, and why does it matter to clients?
8. Revocation fails open but JWKS fails closed. Justify both choices.
9. What is IDOR, and which permission class prevents it?
10. Why is `TokenUser` not a Django model?
11. What is the current revocation gap, and which phase closes it?
