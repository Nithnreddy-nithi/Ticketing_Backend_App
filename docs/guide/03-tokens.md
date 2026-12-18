# Chapter 03 — Tokens (Phase 4)

Folder: `services/user_service/tokens/`. This chapter answers one question: **how can four services agree on "who is this caller" without asking each other on every request?**

```
tokens/
├── models.py          SigningKey (RSA key pairs), RefreshToken (rotation chain)
├── keys.py            generate / encrypt / rotate keys, build the JWKS
├── access.py          create and verify access tokens (JWT)
├── refresh.py         refresh rotation, reuse detection, grace replay, logout
├── revocation.py      "log this user out everywhere"
├── authentication.py  DRF plug-in: Bearer token → request.user
├── views.py, urls.py  login, refresh, logout, logout-all, JWKS, key admin
└── management/commands/ ensure_signing_key, rotate_signing_key
```

---

## 1. Authentication with tokens: the big picture

### 1.1 Sessions vs tokens
- **Server sessions** (classic Django): after login, the server stores "session abc123 = Alice" in a table and gives the browser a cookie `sessionid=abc123`. Every request means a lookup in that table. With four services, either all of them share the session table (coupling) or all of them call the User Service on every request (a bottleneck and a single point of failure).
- **Self-contained tokens** (our choice): after login, the server gives the client a **signed statement**: "this is user 8f6c…, role customer, valid until 17:27". Any service can **verify the signature** locally and trust the contents. No lookup, no network call.

### 1.2 The two-token design
| | Access token | Refresh token |
|---|---|---|
| Format | JWT (signed, readable) | Random string (opaque) |
| Lifetime | **5 minutes** | **14 days** |
| Sent to | every service, on every request | **only** the User Service, only to get new tokens |
| Verified by | signature (no DB) | database lookup |
| Can be revoked instantly? | No (that's the trade-off) | Yes (delete or mark the row) |

**Why two?** A token checked only by signature can't be "un-issued". So we make it **short-lived**: a stolen access token is useful for at most 5 minutes. To avoid making users log in every 5 minutes, a long-lived refresh token, checked against the database and therefore revocable, mints new access tokens.

---

## 2. JWT, piece by piece

A JWT (JSON Web Token, RFC 7519) is three **base64url** parts joined by dots:

```
eyJhbGciOiJSUzI1NiIsImtpZCI6IjIwMjYxMjE3LWRkY2NmYTZkIiwidHlwIjoiSldUIn0   ← header
.eyJpc3MiOiJ0aWNrZXRpbmctdXNlci1zZXJ2aWNlIiwiYXVkIjoidGlja2V0aW5nLWFwaSIs… ← payload (claims)
.MEUCIQDf…                                                                   ← signature
```

**base64url** is base64 with `-` and `_` instead of `+` and `/`, and no `=` padding, so it is safe in URLs and headers. **It is an encoding, not encryption.** Anyone holding the token can read it (paste one into jwt.io). That's why:

> **Never put secrets or personal data in a JWT.** Ours carries no email (the test `assert "email" not in claims` guards it).

### 2.1 Header
```json
{"alg": "RS256", "kid": "20261217-ddccfa6d", "typ": "JWT"}
```
- `alg`: the signature algorithm. *We never trust this field when verifying* (section 5).
- `kid`: **key ID**, which public key verifies this token (section 4).

### 2.2 Claims (`access.py`)
| Claim | Meaning | Why we need it |
|---|---|---|
| `iss` | issuer: `ticketing-user-service` | Reject tokens minted by anyone else |
| `aud` | audience: `ticketing-api` | A token minted for a different system (sharing the same keys) is useless here |
| `sub` | subject: the user's UUID | The **only** identity other services see |
| `role` | `customer` / `organizer` / `admin` | Lets other services authorize without asking the User Service |
| `jti` | unique token ID | Log correlation; a future per-token deny-list |
| `iat` | issued-at, Unix seconds | Compared with the revocation cut-off (section 9) |
| `exp` | expiry = `iat + 300` | After this, the token is dead |

### 2.3 The signature
`signature = Sign(private_key, base64url(header) + "." + base64url(payload))`

Change **one character** of the header or payload and the signature no longer matches. The test `test_tampered_payload_is_rejected` edits `"role":"customer"` to `"admin"` and gets 401.

---

## 3. Symmetric vs asymmetric signing: why RS256

| | HS256 (symmetric, HMAC) | RS256 (asymmetric, RSA) |
|---|---|---|
| Keys | **One** shared secret signs *and* verifies | **Private key** signs, **public key** verifies |
| Who must hold what | Every verifier holds the secret | Verifiers hold only the public key |
| If the Booking Service is compromised | Attacker can **mint tokens** for any user | Attacker can only verify tokens, which is harmless |

With HS256, all four services would hold the "master key". Any one breach compromises everything. With RS256, **only the User Service can create tokens**; the others can only check them. That's the whole basis of *centralised issuing, decentralised verification*.

**How RSA signing works (intuition):** the key pair is mathematically linked. The private key is a large secret number `d`; the public key is `(n, e)`, with `e = 65537`. Signing raises a hash of the message to the power `d` mod `n`; verifying raises the signature to the power `e` mod `n` and compares it with the hash. Only someone with `d` can produce a value that verifies, but anyone with `(n, e)` can check it. **RS256** = RSA signature over a **SHA-256** hash of the message. We use 2048-bit keys, the current standard minimum.

---

## 4. `kid` and JWKS: publishing public keys

**JWKS** (JSON Web Key Set) is a standard JSON document listing public keys:
```json
{"keys": [{"kty": "RSA", "kid": "20261217-ddccfa6d", "alg": "RS256", "use": "sig",
           "n": "z5LOq7au65x…", "e": "AQAB"}]}
```
- `kty` key type · `n` RSA modulus · `e` public exponent (`AQAB` = 65537 in base64url) · `use: sig` for signing · `kid` the ID.
- **No `d`**: the private exponent never appears. The test `assert not any("d" in k ...)` guards it.

Served at **`/.well-known/jwks.json`**. `/.well-known/` is a standard location for discovery documents (RFC 8615), which is why it's outside `/api/v1`.

**Why a list?** During key rotation (section 11), two or three keys are valid at once. The `kid` in each token's header says which to use.

**`Cache-Control: public, max-age=300`** lets verifiers (and any HTTP cache) keep the JWKS for 5 minutes. This is why the User Service can be **down** and the other services keep authenticating: they already have the keys. (Phase 5 builds that caching into the other services.)

The test `test_another_service_can_verify_using_only_the_jwks` simulates a different service: it downloads the JWKS, picks the key by `kid` and verifies a token with plain PyJWT. No database, no private key.

---

## 5. Verifying a token safely (`access.decode_access_token`)

```python
header = jwt.get_unverified_header(token)        # 1. read kid WITHOUT trusting anything
kid = header.get("kid")
public_key = get_public_key(kid)                  # 2. look it up in OUR key store
if public_key is None: raise jwt.InvalidTokenError("unknown kid")
return jwt.decode(token, public_key,
                  algorithms=["RS256"],           # 3. algorithm fixed by US
                  audience=..., issuer=...,       # 4. iss / aud must match
                  leeway=30,                      # 5. clock-skew tolerance for exp
                  options={"require": [...]})     # 6. all claims must be present
```

### 5.1 Attack: `alg: none`
The JWT spec includes an "unsigned" algorithm `none`. An attacker writes `{"alg":"none"}`, any payload they like (`"role":"admin"`) and an empty signature. A naïve library that obeys the header says "no signature required ✔". **Defence:** we pass `algorithms=["RS256"]`, so anything else is rejected. Test: `test_alg_none_token_is_rejected`.

### 5.2 Attack: RS256 → HS256 algorithm confusion
Cleverer. The attacker:
1. Downloads our **public** key (it's public).
2. Writes a header `{"alg":"HS256"}` and signs the token with **HMAC using the public key bytes as the secret**.
3. A naïve verifier reads `alg: HS256` and calls `verify(token, key=<our public key>)` with HMAC, which **succeeds**, because the attacker used exactly that key.

**Defence:** the same fixed `algorithms=["RS256"]`. Test: `test_rs256_to_hs256_confusion_attack_is_rejected` builds this forged token by hand with Python's `hmac` module and proves we reject it.

> Rule: **the server decides the algorithm, never the token.**

### 5.3 Attack: attacker-supplied keys
JWT headers can carry `jku`/`x5u` (a URL to fetch keys from) or an embedded `jwk`. If a verifier fetched keys from wherever the token says, the attacker would point to their own key. **We only look up `kid` in our own store** and ignore everything else. An unknown `kid` is simply rejected (`test_unknown_kid_is_rejected`).

### 5.4 Leeway and clock skew
Servers' clocks drift by seconds. A token issued by the User Service at 12:00:00 might look "issued in the future" to a service whose clock reads 11:59:58. `leeway=30` tolerates 30 s of skew on `exp`/`iat`. Too much leeway would extend stolen tokens' lives.

### 5.5 Required claims
`options={"require": ["iss","aud","sub","role","jti","iat","exp"]}`. A token missing `exp` would otherwise be treated as **never expiring**.

---

## 6. The DRF authentication class (`authentication.py`)

DRF calls `authenticate(request)` for each request:

```python
parts = get_authorization_header(request).split()     # b"Bearer eyJ..."
if not parts or parts[0].lower() != b"bearer": return None
```
- **Returning `None`** means "this request isn't for me". DRF then tries other authenticators or treats the caller as anonymous.
- **Raising `AuthenticationFailed`** means "a token was presented and it's bad", which gives a **401**.

We map errors to precise codes: `token_expired` (the client should refresh), `token_invalid` (the client should log in again), `user_inactive`, `token_revoked`, `token_malformed`.

**User Service extra checks.** This service owns the users table, so after verifying the signature it loads the user (one primary-key lookup) and checks `is_active` and `iat` against `tokens_valid_after`. So **inside the User Service, revocation is instant**, and `request.user.role` comes from the database, not the possibly stale claim. The other services (Phase 5) will trust the claims and learn about revocations via events.

**`authenticate_header()`** returns `'Bearer realm="ticketing"'`. If an authenticator provides this, DRF answers unauthenticated requests with **401 + `WWW-Authenticate`**. Without it, DRF answers **403**, which would wrongly mean "you're known but not allowed".

---

## 7. Login (`views.LoginView`)

```python
user = authenticate(request, email=..., password=...)
```
Django's `authenticate()` loops over `AUTHENTICATION_BACKENDS`. Ours is `ModelBackend`, which:
1. Calls `User.objects.get_by_natural_key(email)`, which normalises the email.
2. **If the user doesn't exist, it still runs the password hasher** on a dummy user. Without this, "unknown email" would answer in 1 ms and "wrong password" in 100 ms (Argon2). An attacker could measure the difference and discover which emails are registered (a **timing attack** enabling **user enumeration**).
3. `check_password` → upgrades old hashes (chapter 02).
4. Rejects inactive users (`user_can_authenticate`), **after** the password check.

All failures return the **same** `401 invalid_credentials`. Telling the client "wrong password" vs "no such user" vs "disabled" would leak account information.

Then `issue_token_pair()` starts a new refresh **family** (section 8) and returns:
```json
{"access_token": "...", "expires_in": 300, "refresh_token": "...", "refresh_expires_at": "...", "token_type": "Bearer"}
```
`update_last_login` records the time for auditing.

---

## 8. Refresh tokens: rotation and reuse detection (`refresh.py`)

### 8.1 Opaque and hashed
```python
raw = secrets.token_urlsafe(32)                 # 32 random bytes = 256 bits
token_hash = hashlib.sha256(raw.encode()).hexdigest()
```
- **`secrets`, not `random`.** The `random` module is predictable (it's a Mersenne Twister seeded from the clock). `secrets` uses the OS's cryptographically secure generator.
- **Opaque**: the string means nothing by itself. All information is in the database row. Unlike a JWT, it can be revoked by changing that row.
- **Only the hash is stored.** If `refresh_tokens` leaks, the attacker can't use any token from it, the same reason we hash passwords.
- **Why plain SHA-256 here, but Argon2 for passwords?** Slow hashing defends against *guessing*. Passwords are low-entropy (people choose them), so guessing works. A 256-bit random token has 2²⁵⁶ possibilities, so guessing is physically impossible. A fast hash is enough and keeps refresh cheap.

### 8.2 Families and rotation
```
login ─► R1 ─refresh─► R2 ─refresh─► R3        all share one family_id
```
Each refresh **consumes** the presented token (`used_at = now`), creates a successor in the **same family**, and links them (`replaced_by`). A refresh token works **once**.

### 8.3 Reuse detection: catching thieves
Suppose an attacker steals R1 (malware, a leaked log, a stolen laptop backup):
- If the **user** refreshes first: R1 becomes used. Later the attacker presents R1 → "already used" → **reuse**.
- If the **attacker** refreshes first: they get R2, and R1 is used. Later the user's app presents R1 → **reuse**.

Either way, **someone presented a consumed token**. We can't tell who is the thief, so we **revoke the entire family**: R1, R2, R3, and whatever the attacker holds. The user logs in again (a minor inconvenience), and the attacker is locked out. Other families (the user's phone, a separate login) are unaffected (`test_other_families_survive_reuse_detection`).

### 8.4 The concurrency problem: two tabs
Two browser tabs share one refresh token. Both notice the access token expired and refresh **at the same millisecond**:

**Without a lock:**
```
Tab A: SELECT R1 → used_at NULL ✔ → create R2a, mark R1 used
Tab B: SELECT R1 → used_at NULL ✔ → create R2b, mark R1 used      ← family FORKS
```
**With `select_for_update()`:**
```
Tab A: SELECT R1 FOR UPDATE  → gets lock → rotates → COMMIT (lock released)
Tab B: SELECT R1 FOR UPDATE  → WAITS…… → now sees used_at set → "reuse!?"
```
The fork is gone, but Tab B now looks like a thief, and the family gets revoked. **A legitimate user gets logged out for opening two tabs.** That's unacceptable.

### 8.5 The grace window and replay cache
The fix: when Tab A rotates successfully, it stores the pair it issued in Redis, keyed by the **old** token's hash, for 10 seconds:
```python
_store_replay(token_hash, pair)     # cache.set("refresh-replay:<hash>", pair, timeout=10)
```
When Tab B arrives with a used token **within 10 s** and a replay entry exists, it gets **the identical pair** Tab A received, with no revocation. Now both tabs hold the same valid R2.

**Subtle point 1: write the replay entry *before* COMMIT.**
Tab B is blocked on the row lock until Tab A commits. If Tab A wrote the cache entry *after* commit (e.g. in `transaction.on_commit`), there would be a tiny window: A commits → B wakes up → B reads the cache → **empty** → B calls it theft. Writing it *before* commit guarantees it exists when B wakes up. (If A's transaction rolled back afterwards, the cached pair would contain a token that doesn't exist in the DB, which is harmless.)

**Subtle point 2: the cache must be shared between processes.**
Gunicorn runs 3 worker **processes**. Tab A may hit worker 1, Tab B worker 3. An in-process cache (`LocMemCache`) would be invisible across workers. Redis is shared. The live smoke test ran 2 workers and confirmed the replay worked.

**Subtle point 3: Redis down.**
`_store_replay` / `_load_replay` catch errors. Without Redis, the grace window disappears, but **rotation and reuse detection still work**, because they're database-only. Test: `test_rotation_still_works_when_redis_is_down`.

**Trade-off (ADR-018):** an attacker replaying a stolen token **within 10 s** of the user's own refresh receives the same pair. That window is tiny, and any later reuse still triggers detection.

### 8.6 The rollback trap: raise *after* the transaction
```python
with transaction.atomic():
    ...
    RefreshToken.objects.filter(family_id=...).update(revoked_at=now, revoked_reason="reuse_detected")
    reused_family = current.family_id
    # no raise here!
logger.warning(...)
raise RefreshError(..., code="refresh_reused")     # outside the block
```
If we raised `RefreshError` **inside** the `with` block, `atomic()` would see an exception and **roll back**, including the family revocation we just wrote. We'd correctly tell the attacker "401", but their R3 would stay valid. This is a **silent security bug**: everything *looks* right.

We proved the test catches it: the bug was planted on purpose, `test_reuse_after_grace_revokes_whole_family_and_revocation_is_persisted` failed with `assert not True`, and then the code was restored. (This technique is called **mutation testing**; see chapter 04.)

### 8.7 Other refresh checks, in order
`revoked_at` set → `refresh_revoked` · `expires_at` past → `refresh_expired` · user inactive → `user_inactive` · then the used/unused logic. Each has a distinct code so clients know whether to retry or send the user to login.

### 8.8 Logout
- **`POST /auth/logout {refresh_token}`** revokes that token's **family**. It needs **no access token**, because possessing the refresh token *is* the proof. Otherwise a user whose access token expired couldn't log out. It's **idempotent**: an unknown or already-revoked token still gets 204.
- **`POST /auth/logout-all`** (authenticated) runs `revoke_all_sessions`: every family plus an access-token cut-off.

**Honest limitation (ADR-005):** after a plain logout, the access token the client already holds stays valid for up to 5 minutes. It's not stored anywhere we can delete it. Clients should discard it. `logout-all` closes that gap inside the User Service, and Phase 7 extends it to the other services.

---

## 9. Revocation: the cut-off timestamp (`revocation.py`)

```python
def revoke_all_sessions(user, *, reason):
    cutoff = timezone.now().replace(microsecond=0)
    User.objects.filter(pk=user.pk).update(tokens_valid_after=cutoff)
    RefreshToken.objects.filter(user_id=user.pk, revoked_at__isnull=True).update(revoked_at=now, revoked_reason=reason)
```
One function, called by password change, deactivation, role change and logout-all, always **inside the caller's transaction**, so "password changed" and "sessions revoked" commit together or not at all.

**Instead of listing every token to revoke** (we don't store access tokens), we store **one timestamp**: "anything issued before this moment is invalid". The check is `iat < tokens_valid_after → reject`.

### 9.1 Why whole seconds (ADR-016)
`iat` in a JWT is a **whole number of seconds**. Suppose the cut-off were stored precisely as `12:00:00.400` and the user logs in again at `12:00:00.900`. The new token gets `iat = 12:00:00`, which is **less than** `12:00:00.400`, so the **fresh token would be rejected**. The user changes their password, logs in, and gets 401.

Flooring the cut-off to `12:00:00` fixes that. The price: a token issued **in that same second but before** the revocation (e.g. at `12:00:00.100`) also survives. That window is at most 1 second.

This was discovered the honest way: the first version of `test_password_change_revokes_every_session…` **failed**, because it issued and revoked a token within the same second. The fix was to make the test realistic (tokens issued 5 s earlier) **and** add a separate test that pins the 1-second behaviour, so nobody changes the semantics by accident.

### 9.2 What Phase 7 adds
`revoke_all_sessions` will also write a `user.tokens_revoked` event to the **outbox**. Event, Search and Booking will store `revoked_before[user_id]` in Redis and reject older tokens. If RabbitMQ is down, those services' worst case is the 5-minute access TTL.

---

## 10. Signing keys: storage and encryption (`models.SigningKey`, `keys.py`)

### 10.1 Encryption at rest with Fernet
```python
private_key_encrypted = Fernet(SIGNING_KEY_ENCRYPTION_KEY).encrypt(private_pem)
```
The RSA private key is the crown jewel: whoever has it can mint admin tokens. If it were stored as plain PEM in the database, **any database backup or dump would contain it**.

**Fernet** (from the `cryptography` library) is "authenticated symmetric encryption done right":
- AES-128 in CBC mode for confidentiality, plus HMAC-SHA256 for **integrity**, so tampered ciphertext is rejected, not decrypted into garbage.
- A random IV per message, plus a timestamp. Tokens start with `gAAAAA` (version byte 0x80). The test `test_private_key_is_encrypted_at_rest` checks there's no `PRIVATE KEY` text in the column.

The **encryption key** lives only in an environment variable (`SIGNING_KEY_ENCRYPTION_KEY`). An attacker now needs **both** the database **and** the environment. (In production, that key would live in a secret manager or KMS. The settings refuse to start with the dev default when `DEBUG=false`.)

### 10.2 PEM, PKCS#8, SubjectPublicKeyInfo
- **PEM** is a text wrapper (`-----BEGIN PRIVATE KEY-----` + base64 + `-----END…`).
- **PKCS#8** is the standard structure for private keys; **SubjectPublicKeyInfo** for public keys.
- We use `NoEncryption()` for the PEM itself because Fernet does the encryption.

### 10.3 `lru_cache`: caching parsed keys
```python
@lru_cache(maxsize=16)
def _private_key_for(kid, encrypted): ...
```
Decrypting and parsing a key costs about 1 ms. Login and refresh happen often. `lru_cache` memoises the result **per process**: same arguments, cached result. This is safe because a `kid`'s key material **never changes**. A pruned key lingering in the cache is harmless, since every token it signed has expired.

---

## 11. Key lifecycle and zero-downtime rotation

### 11.1 Why rotate at all?
- Limit damage if a key leaked unnoticed.
- Compliance policies (e.g. yearly rotation).
- To **practise** it, so that an emergency rotation after a real leak is routine, not panic.

### 11.2 The states
```
NEXT     published in JWKS, signs nothing yet       ← verifiers learn it
ACTIVE   signs every new token (exactly one)
RETIRED  signs nothing, still in JWKS               ← old tokens still verify
(pruned) removed from JWKS and the database
```

### 11.3 Why the order matters
Verifiers cache the JWKS for up to 300 s. Suppose we generated a key and **immediately** signed with it: a verifier with a 4-minute-old cached JWKS sees an unknown `kid` → **every new login fails** on that service until its cache expires. So:

```
1. generate_next_key()        k2 appears in JWKS, signs nothing
2. wait ≥ JWKS max-age        all verifiers' caches now contain k2
3. activate_next_key()        k2 signs; k1 → RETIRED
4. wait ≥ access TTL + leeway no unexpired k1 token exists anymore
5. prune_retired_keys()       k1 leaves JWKS
```
The code **enforces** steps 2 and 4: `activate_next_key` refuses if the NEXT key is younger than `JWKS_MAX_AGE_SECONDS` (unless `force=True`, used in emergencies). `prune_retired_keys` only deletes keys retired longer than `ACCESS_TTL + LEEWAY`. The live run showed: *"NEXT key published 0s ago; verifiers may cache JWKS for 300s. Wait, or pass force=True."*

### 11.4 Partial unique indexes: "at most one ACTIVE"
```python
models.UniqueConstraint(fields=["status"], condition=models.Q(status="active"), name="signing_keys_one_active")
```
This generates `CREATE UNIQUE INDEX … ON signing_keys(status) WHERE status = 'active'`. A **partial index** covers only rows matching the `WHERE`. Uniqueness on `status` *among active rows* means **at most one active key**, while any number of retired keys can coexist.

**Ordering consequence in `activate_next_key`:** we must **retire the old key first**, then activate the new one. If we activated first, there would momentarily be two ACTIVE rows, and PostgreSQL checks unique indexes per statement, so it would reject the UPDATE.

### 11.5 The bootstrap race: no leader election needed
`ensure_active_key()` runs at every container start. Two replicas start at the same moment, both see "no ACTIVE key", and both try to INSERT one:
```python
try:
    with transaction.atomic():
        key.save(force_insert=True)
except IntegrityError:
    return SigningKey.objects.get(status=ACTIVE)    # the other replica won: use its key
```
The partial unique index lets exactly one INSERT win. The loser reads the winner's key. This is the same **"let the database arbitrate"** pattern as registration, and it replaces distributed locks or leader election entirely.

### 11.6 Emergency: private key leaked
`generate` → `activate --force` → prune the leaked kid right away (its tokens die early, which is acceptable in an emergency) → a global cut-off (Phase 7). Every token signed with the leaked key stops verifying the moment its `kid` leaves the key store.

### 11.7 Management commands
`manage.py ensure_signing_key` and `manage.py rotate_signing_key generate|activate [--force]|prune|status` are thin wrappers around `keys.py`. They follow the same rules as the admin API (`GET/POST /api/v1/admin/signing-keys`), because both call the same functions.

---

## 12. Data model recap

```
users 1 ──── * refresh_tokens            (real FK: same service, same DB)
                 │ family_id   groups a login's chain
                 │ replaced_by points to the successor (OneToOne to self)
signing_keys  (independent; at most 1 ACTIVE, at most 1 NEXT)
```
Indexes on `refresh_tokens`: `token_hash` UNIQUE (lookup on every refresh) · `family_id` (revoke a family) · `(user, revoked_at)` (revoke all for a user) · `expires_at` (future cleanup job).

**Why is a foreign key fine here but forbidden between services?** Both tables live in `users_db` and are owned by the same service, so their consistency is one team's concern, in one transaction. Across services there is no shared transaction, so a foreign key is impossible, and trying to fake one couples deployments.

---

## Self-check

1. Why can't a 5-minute access token be revoked instantly, and why is that acceptable?
2. Is a JWT encrypted? What must never go in its payload?
3. Explain in two sentences why RS256 lets Booking verify tokens without being able to forge them.
4. What is `kid` for, and why does the JWKS contain several keys at times?
5. Walk through the RS256 → HS256 confusion attack. Which single argument defeats it?
6. Why does `ModelBackend` hash a password even when the email doesn't exist?
7. Why is the refresh token hashed with SHA-256 rather than Argon2?
8. Describe reuse detection when (a) the user refreshes first, (b) the attacker refreshes first.
9. What goes wrong with two tabs **without** `select_for_update`? And **with** it but without the replay cache?
10. Why is the replay entry written before COMMIT and not in `on_commit`?
11. Why must the replay cache be Redis and not in-process memory?
12. What security bug appears if `RefreshError` is raised inside the `atomic()` block?
13. Why is `tokens_valid_after` floored to whole seconds? What's the cost?
14. Why must the old key be retired *before* the new one is activated?
15. How does `ensure_active_key` stay safe when two containers start simultaneously?
16. What does an attacker need to forge tokens, given the private key is Fernet-encrypted in the DB?
